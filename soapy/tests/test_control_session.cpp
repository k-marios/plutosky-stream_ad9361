// Session set-up and lifetime: a daemon that never answers SessionOpened is
// cut off, and one that refuses the session is quoted, while a session that
// opened stays alive past the set-up timeout until the client shuts it down.
// Requests about a stream end with the session that opened it.

#include "Check.hpp"
#include "Control.hpp"

#include <grpcpp/grpcpp.h>

#include <arpa/inet.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <memory>
#include <string>
#include <thread>

using namespace PlutoSky;

namespace {

// What the service does with a session.
enum class Behaviour { Open, Hang, Refuse, AnswerWrong, Report, EndOnStop, RefuseGain };

const char *const kRefusal = "the daemon can serve at most 1 control sessions at once";

class TestControlService : public plutosky::v1::Control::Service {
public:
    explicit TestControlService(Behaviour behaviour) : behaviour_(behaviour) {}

    grpc::Status GetInfo(grpc::ServerContext *, const plutosky::v1::GetInfoRequest *,
                         plutosky::v1::BoardInfo *response) override
    {
        response->set_serial("TEST0001");
        response->set_version("test");
        response->set_chip("ad9361");
        response->set_channels(1);
        response->set_min_rate_hz(1);
        response->set_max_rate_hz(100000000);
        return grpc::Status::OK;
    }

    grpc::Status Session(grpc::ServerContext *context,
                         grpc::ServerReaderWriter<plutosky::v1::SessionEvent,
                                                  plutosky::v1::SessionCommand> *stream) override
    {
        plutosky::v1::SessionCommand command;
        if (behaviour_ == Behaviour::Refuse)
            return grpc::Status(grpc::StatusCode::RESOURCE_EXHAUSTED, kRefusal);
        if (!stream->Read(&command)) return grpc::Status::OK;
        plutosky::v1::SessionEvent status;
        status.mutable_status()->set_ticks(1);
        if (behaviour_ == Behaviour::AnswerWrong) stream->Write(status);
        if (behaviour_ == Behaviour::AnswerWrong || behaviour_ == Behaviour::Hang)
        {
            while (!context->IsCancelled())
                std::this_thread::sleep_for(std::chrono::milliseconds(5));
            return grpc::Status::OK;
        }
        sessions_.fetch_add(1);
        plutosky::v1::SessionEvent opened;
        opened.mutable_opened()->set_session_id("test-session");
        opened.mutable_opened()->set_status_interval_ms(10);
        if (!stream->Write(opened)) return grpc::Status::OK;
        while (behaviour_ == Behaviour::Report && !context->IsCancelled())
        {
            stream->Write(status);
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        }
        while (behaviour_ == Behaviour::EndOnStop && !context->IsCancelled())
        {
            if (stops_.load() == sessions_.load()) return grpc::Status::OK;
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        }
        // Keep the session open until the client closes it.
        while (stream->Read(&command)) {}
        return grpc::Status::OK;
    }

    grpc::Status SetGain(grpc::ServerContext *, const plutosky::v1::SetGainRequest *request,
                         plutosky::v1::GainReply *response) override
    {
        if (behaviour_ == Behaviour::RefuseGain)
            return grpc::Status(grpc::StatusCode::UNAVAILABLE, "the radio does not answer");
        response->set_db(request->db());
        return grpc::Status::OK;
    }

    grpc::Status OpenStream(grpc::ServerContext *, const plutosky::v1::OpenStreamRequest *,
                            plutosky::v1::OpenStreamReply *response) override
    {
        response->set_stream_id(7);
        return grpc::Status::OK;
    }

    // Ends the session with EndOnStop, and never answers.
    grpc::Status StopStream(grpc::ServerContext *context, const plutosky::v1::StreamRef *,
                            plutosky::v1::Empty *) override
    {
        stops_.fetch_add(1);
        while (!context->IsCancelled())
            std::this_thread::sleep_for(std::chrono::milliseconds(5));
        return grpc::Status::OK;
    }

    grpc::Status CloseStream(grpc::ServerContext *, const plutosky::v1::StreamRef *,
                             plutosky::v1::Empty *) override
    {
        closes_.fetch_add(1);
        return grpc::Status::OK;
    }

    int sessions() const { return sessions_.load(); }
    int closes() const { return closes_.load(); }

private:
    Behaviour behaviour_;
    std::atomic<int> sessions_{0};
    std::atomic<int> stops_{0};
    std::atomic<int> closes_{0};
};

class TestServer {
public:
    explicit TestServer(Behaviour behaviour) : service_(behaviour)
    {
        grpc::ServerBuilder builder;
        builder.AddListeningPort("127.0.0.1:0", grpc::InsecureServerCredentials(), &port_);
        builder.RegisterService(&service_);
        server_ = builder.BuildAndStart();
    }

    ~TestServer()
    {
        if (server_) server_->Shutdown();
    }

    bool ok() const { return server_ != nullptr && port_ != 0; }
    int port() const { return port_; }
    TestControlService &service() { return service_; }

private:
    TestControlService service_;
    int port_ = 0;
    std::unique_ptr<grpc::Server> server_;
};

// The Session stream must outlive the set-up timeout: a ClientContext deadline
// would cancel it and mark every session lost once the timeout passes.
static void testSessionStaysAlivePastSetupTimeout()
{
    TestServer server(Behaviour::Open);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 300000);
    CHECK_NEAR(client.setGain(plutosky::v1::DIRECTION_RX, 0, 12.5), 12.5, 1e-9);
    std::this_thread::sleep_for(std::chrono::milliseconds(900));
    CHECK(!client.sessionLost());
    CHECK_NEAR(client.setGain(plutosky::v1::DIRECTION_RX, 0, 13.5), 13.5, 1e-9);
    CHECK_EQ(server.service().sessions(), 1);
}

// What a call that needs a session fails with, empty if it does not.
static std::string setupFailure(ControlClient &client, long long &elapsedMs)
{
    const auto started = std::chrono::steady_clock::now();
    std::string message;
    try
    {
        client.setGain(plutosky::v1::DIRECTION_RX, 0, 12.5);
    }
    catch (const std::exception &error)
    {
        message = error.what();
    }
    elapsedMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - started).count();
    return message;
}

// A daemon that accepts the Session call but never answers SessionOpened must
// fail session set-up after the set-up timeout, not block forever.
static void testHangingSessionSetupTimesOut()
{
    TestServer server(Behaviour::Hang);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 300000);
    long long elapsedMs = 0;
    const std::string message = setupFailure(client, elapsedMs);
    CHECK(message.find("no answer in time") != std::string::npos);
    CHECK(elapsedMs >= 200 && elapsedMs < 2000);
}

// A board that has gone silent does not even answer a new connection. Here a socket
// that nobody reads takes the place of the server.
static void testSilentBoardTimesOut()
{
    std::unique_ptr<TestServer> server(new TestServer(Behaviour::Open));
    CHECK(server->ok());
    ControlClient client("127.0.0.1", server->port(), 300000);
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    address.sin_port = htons(static_cast<uint16_t>(server->port()));
    server.reset();
    const int listener = ::socket(AF_INET, SOCK_STREAM, 0);
    const int reuse = 1;
    ::setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
    CHECK_EQ(::bind(listener, reinterpret_cast<sockaddr *>(&address), sizeof(address)), 0);
    CHECK_EQ(::listen(listener, 8), 0);

    long long elapsedMs = 0;
    const std::string message = setupFailure(client, elapsedMs);
    CHECK(message.find("no answer in time") != std::string::npos);
    CHECK(elapsedMs >= 200 && elapsedMs < 2000);
    ::close(listener);
}

template <typename Call>
static bool saysSessionLost(const Call &call)
{
    try { call(); }
    catch (const SessionLostError &) { return true; }
    catch (const std::exception &) {}
    return false;
}

static void testStreamRequestsEndWithTheirSession()
{
    TestServer server(Behaviour::EndOnStop);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 10000000);
    OpenStreamParams params;
    params.format = "cs12";
    const OpenedStream old = client.openStream(params);
    CHECK(client.sessionOpen(old.session));

    // The session ends while the request waits for its answer.
    const auto started = std::chrono::steady_clock::now();
    CHECK(saysSessionLost([&] { client.stopStream(old.session, old.streamId); }));
    CHECK(std::chrono::steady_clock::now() - started < std::chrono::seconds(3));
    CHECK(!client.sessionOpen(old.session));
    CHECK(saysSessionLost([&] { client.setStreamTxGain(old.session, 0, 0.0, false); }));
    CHECK(saysSessionLost([&] { client.startStream(old.session, old.streamId, false, 0); }));
    CHECK_EQ(server.service().sessions(), 1);

    // A stream of the next session can have the same number.
    const OpenedStream next = client.openStream(params);
    CHECK_EQ(next.streamId, old.streamId);
    CHECK(saysSessionLost([&] { client.closeStream(old.session, old.streamId); }));
    CHECK_EQ(server.service().closes(), 0);
    client.closeStream(next.session, next.streamId);
    CHECK_EQ(server.service().closes(), 1);
    CHECK_EQ(server.service().sessions(), 2);
}

static void testFailedMuteDoesNotHoldUpTheStop()
{
    TestServer server(Behaviour::RefuseGain);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 10000000);
    OpenStreamParams params;
    params.format = "cs12";
    const OpenedStream opened = client.openStream(params);
    // The fastest of a few, so that a busy computer does not count.
    auto fastest = std::chrono::steady_clock::duration::max();
    for (int attempt = 0; attempt < 10; attempt++)
    {
        const auto started = std::chrono::steady_clock::now();
        std::string message;
        try { client.setStreamTxGain(opened.session, 0, 0.0, true); }
        catch (const std::exception &error) { message = error.what(); }
        fastest = std::min(fastest, std::chrono::steady_clock::now() - started);
        CHECK_STR(message, "plutosky: set_gain: the radio does not answer");
    }
    CHECK(fastest < std::chrono::milliseconds(100));
}

static void testRefusedSessionTellsTheReason()
{
    TestServer server(Behaviour::Refuse);
    CHECK(server.ok());
    // The refusal can arrive before or after the client's first message.
    for (int attempt = 0; attempt < 20; attempt++)
    {
        ControlClient client("127.0.0.1", server.port(), 5000000);
        long long elapsedMs = 0;
        CHECK_STR(setupFailure(client, elapsedMs),
                  std::string("plutosky: cannot open a control session: ") + kRefusal);
    }
}

// The daemon's side of such a session stays open, so only the client can end it.
static void testUnexpectedFirstAnswerEndsTheSetup()
{
    TestServer server(Behaviour::AnswerWrong);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 5000000);
    long long elapsedMs = 0;
    CHECK(setupFailure(client, elapsedMs).find("cannot open a control session") !=
          std::string::npos);
    CHECK(elapsedMs < 2000);
}

static void testNoHandlerRunsAfterShutdown()
{
    TestServer server(Behaviour::Report);
    CHECK(server.ok());
    ControlClient client("127.0.0.1", server.port(), 300000);
    std::atomic<int> started{0};
    std::atomic<int> finished{0};
    client.setStatusHandler([&](const plutosky::v1::StatusTick &) {
        started.fetch_add(1);
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
        finished.fetch_add(1);
    });
    client.setGain(plutosky::v1::DIRECTION_RX, 0, 12.5);
    for (int waited = 0; started.load() == 0 && waited < 2000; waited += 5)
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    CHECK(started.load() > 0);

    client.shutdown();
    const int atShutdown = started.load();
    CHECK_EQ(finished.load(), atShutdown);
    client.shutdown();
    std::this_thread::sleep_for(std::chrono::milliseconds(100));
    CHECK_EQ(started.load(), atShutdown);
}

}  // namespace

static void testControlTargetBracketsIpv6()
{
    CHECK_STR(controlTarget("127.0.0.1", 30000), "127.0.0.1:30000");
    CHECK_STR(controlTarget("panel.local", 30001), "panel.local:30001");
    CHECK_STR(controlTarget("::1", 30000), "[::1]:30000");
    CHECK_STR(controlTarget("fe80::1", 30000), "[fe80::1]:30000");
    CHECK_STR(controlTarget("[::1]", 30000), "[::1]:30000");
}

int main()
{
    testControlTargetBracketsIpv6();
    testSessionStaysAlivePastSetupTimeout();
    testHangingSessionSetupTimesOut();
    testSilentBoardTimesOut();
    testStreamRequestsEndWithTheirSession();
    testFailedMuteDoesNotHoldUpTheStop();
    testRefusedSessionTellsTheReason();
    testUnexpectedFirstAnswerEndsTheSetup();
    testNoHandlerRunsAfterShutdown();
    return PlutoSkyTest::summarize("test_control_session");
}
