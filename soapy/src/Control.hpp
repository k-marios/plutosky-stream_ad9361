// Client for the daemon's gRPC control service in proto/plutosky/v1/control.proto,
// plus the UDP broadcast discovery probe.

#pragma once

#include "plutosky/v1/control.grpc.pb.h"

#include <grpcpp/grpcpp.h>

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace PlutoSky {

static const int kDefaultControlPort = 30000;
static const int kDiscoveryPort = 30001;
static const char *const kDiscoveryProbe = "plutosky-stream?";
// set_sample_rate reruns the LVDS calibration on the board, which takes a few seconds.
static const long kDefaultRequestTimeoutUs = 10000000;
// A daemon that accepts the Session call but never answers must not hold the
// caller forever.
static const long kSessionSetupTimeoutUs = 5000000;
static const long kDiscoveryTimeoutUs = 400000;

using Direction = plutosky::v1::Direction;

struct DiscoveryResult {
    std::string addr;
    plutosky::v1::DiscoveryReply reply;
};

std::vector<DiscoveryResult> discover(long timeoutUs = kDiscoveryTimeoutUs,
                                      int port = kDiscoveryPort);

// The gRPC target for an address and port, bracketing an IPv6 literal.
std::string controlTarget(const std::string &addr, int port);

struct BoardInfo {
    std::string serial;
    std::string version;
    std::string chip;
    size_t channels = 1;
    double minRate = 0.0;
    double maxRate = 0.0;
    double minFrequency = 0.0;
    double maxFrequency = 0.0;
    double minBandwidth = 0.0;
    double maxBandwidth = 0.0;
    bool txCalibrated = true;
    std::vector<std::string> formats;
    std::vector<size_t> mtus;
};

// The ranges a device advertises, taken from the daemon's reported
// capabilities. A daemon older than the capability fields reports zeroes, so
// each missing value falls back to the limits this module used before it read
// them from the board.
struct BoardRanges {
    double minFrequencyHz = 70e6;
    double maxFrequencyHz = 6e9;
    double minBandwidthHz = 200e3;
    double maxBandwidthHz = 20e6;
};

BoardRanges boardRanges(const BoardInfo &info);

struct Sensors {
    double temperatureC = 0.0;
    std::vector<double> rssiDbfs;
    bool rxLoLocked = false;
    bool txLoLocked = false;
    bool txRfEnabled = false;
};

// The RFIC blocks a host may change while the radio runs, plus the FIR the
// rate planner loaded. The FIR fields are read-only.
struct HardwareState {
    bool rfdcTracking = true;
    bool bbdcTracking = true;
    bool quadratureTracking = true;
    bool txAutoCal = false;
    // "highest" or "nominal".
    std::string rateGovernor = "nominal";
    uint32_t firFactor = 1;
    std::vector<int16_t> firTaps;
};

// A session of this client. A stream ends with the session that opened it.
struct SessionRef {
    uint64_t number = 0;
    std::string id;
};

struct OpenedStream {
    SessionRef session;
    int64_t streamId = -1;
    int dataPort = 0;
    size_t samplesPerPacket = 0;
    size_t window = 1;
};

struct OpenStreamParams {
    Direction direction = plutosky::v1::DIRECTION_RX;
    std::vector<size_t> channels;
    std::string format;
    size_t mtu = 0;
    std::string hostIp;
    int hostPort = 0;
};

// The rate of each direction, the rate the timebase counts at, and the
// timebase counts one sample of each direction spans.
// The daemon refused a request because of what is running, FAILED_PRECONDITION.
class RefusedError : public std::runtime_error
{
public:
    using std::runtime_error::runtime_error;
};

struct SampleRates
{
    uint32_t rxHz = 0;
    uint32_t txHz = 0;
    uint32_t tickRateHz = 0;
    uint32_t rxTicksPerSample = 1;
    uint32_t txTicksPerSample = 1;
    // Timebase counts the board's rate filter delays each direction by.
    uint32_t rxDelayTicks = 0;
    uint32_t txDelayTicks = 0;
};

// The session of a stream has ended, and the stream with it.
class SessionLostError : public std::runtime_error
{
public:
    SessionLostError()
        : std::runtime_error("plutosky: the control session was lost; close and reopen the stream")
    {}
};

class ControlClient {
public:
    ControlClient(const std::string &addr, int port, long timeoutUs = kDefaultRequestTimeoutUs);
    ~ControlClient();

    ControlClient(const ControlClient &) = delete;
    ControlClient &operator=(const ControlClient &) = delete;

    // Ends the session and waits for a handler that is running. No handler runs
    // after that, and no call may follow. Destroying the client does the same.
    void shutdown();

    // Each call throws std::runtime_error with the daemon's message on failure,
    // or RefusedError, which is one.
    uint64_t setFrequency(Direction direction, size_t channel, uint64_t hz);
    uint64_t frequency(Direction direction, size_t channel);
    // DIRECTION_UNSPECIFIED sets both directions.
    SampleRates setSampleRate(Direction direction, uint32_t hz);
    SampleRates sampleRates();
    uint32_t setBandwidth(Direction direction, size_t channel, uint32_t hz);
    uint32_t bandwidth(Direction direction, size_t channel);
    double setGain(Direction direction, size_t channel, double db);
    double gain(Direction direction, size_t channel);
    // Mode names are manual, slow_attack and fast_attack.
    std::string setGainMode(Direction direction, size_t channel, const std::string &mode);
    std::string gainMode(Direction direction, size_t channel);
    std::vector<std::string> antennas(Direction direction);
    std::string setAntenna(Direction direction, size_t channel, const std::string &name);
    uint64_t hardwareTime();
    uint64_t setHardwareTime(uint64_t ticks);
    HardwareState hardware();
    HardwareState setHardware(const HardwareState &state);
    Sensors sensors();
    OpenedStream openStream(const OpenStreamParams &params);
    // The requests about a stream take its session. Once that is lost they throw
    // SessionLostError at once, also while they wait for an answer, and never open
    // another one.
    // A mute that fails does not wait for the session to end as well, since the stop
    // that follows it is urgent.
    void setStreamTxGain(const SessionRef &session, size_t channel, double db, bool mute);
    // atTicks is honored for receive streams. Zero with timed false starts at once.
    void startStream(const SessionRef &session, int64_t streamId, bool timed, uint64_t atTicks);
    void stopStream(const SessionRef &session, int64_t streamId);
    void closeStream(const SessionRef &session, int64_t streamId);

    // Called from the session thread with every status tick.
    void setStatusHandler(std::function<void(const plutosky::v1::StatusTick &)> handler);
    // Called from the session thread when an open session ends unexpectedly.
    void setSessionLostHandler(std::function<void()> handler);
    // True while the last opened session has ended and has not been replaced.
    bool sessionLost() const { return sessionLost_.load(); }
    bool sessionOpen(const SessionRef &session) const
    {
        return sessionAlive_.load() && session.number == sessionNumber_.load();
    }

    const BoardInfo &info() const { return info_; }
    const std::string &addr() const { return addr_; }
    int port() const { return port_; }

    // Local address the daemon reaches this host on, for open_stream.
    std::string localAddress() const;

    // Returns the threads gRPC started inside this client that hold a
    // time-constraint policy to the standard policy, and reports how many it
    // changed. A host that promotes every thread created while it opens the
    // device would otherwise run gRPC's idle pool as real-time threads.
    // Effective on macOS only.
    size_t restoreLibraryThreadPolicy();

private:
    std::unique_ptr<grpc::ClientContext> callContext(bool session);
    SessionRef ensureSession();
    void streamCall(const SessionRef &session, const char *op,
                    const std::function<grpc::Status(grpc::ClientContext *)> &call,
                    bool awaitLoss = true);
    void sessionLoop();
    void check(const grpc::Status &status, const char *op);
    void recordLibraryThreads(const std::vector<unsigned> &before);

    std::string addr_;
    int port_;
    long timeoutUs_;
    BoardInfo info_;
    std::shared_ptr<grpc::Channel> channel_;
    std::unique_ptr<plutosky::v1::Control::Stub> stub_;

    std::mutex sessionMutex_;
    std::string sessionId_;
    std::atomic<uint64_t> sessionNumber_{0};
    std::atomic<bool> sessionAlive_{false};
    std::atomic<bool> sessionLost_{false};
    std::atomic<bool> shuttingDown_{false};
    std::unique_ptr<grpc::ClientContext> sessionContext_;
    std::unique_ptr<grpc::ClientReaderWriter<plutosky::v1::SessionCommand,
                                             plutosky::v1::SessionEvent>> session_;
    std::thread sessionThread_;

    // The requests about streams that wait for an answer. Held while the session ends.
    std::mutex streamCallsMutex_;
    std::condition_variable streamCallsCv_;
    std::set<grpc::ClientContext *> streamCalls_;

    std::mutex threadsMutex_;
    std::vector<unsigned> libraryThreads_;

    std::mutex handlerMutex_;
    std::function<void(const plutosky::v1::StatusTick &)> statusHandler_;
    std::function<void()> sessionLostHandler_;
};

}  // namespace PlutoSky
