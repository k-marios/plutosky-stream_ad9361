#include "Device.hpp"

#ifdef __APPLE__
#include <mach/mach_time.h>
#endif
#ifdef __linux__
#include <sys/prctl.h>
#endif
#include "ReceiveBuffer.hpp"
#include "RxTimeOffset.hpp"

#include <SoapySDR/Formats.hpp>
#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Time.hpp>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <stdexcept>

namespace PlutoSky {

// The busy wait after each pacing sleep, bounded. TX packets must leave on
// their slots because the board drops frames that arrive back to back while
// it also sends, and a plain sleep wakes too late to hold the spacing.
static const auto kTxSpinTailMin = std::chrono::microseconds(10);
// How long a send waits out a full interface queue, and the wait between tries.
static const auto kTxSendRetryLimit = std::chrono::milliseconds(20);
static const auto kTxSendRetryWait = std::chrono::microseconds(50);
static const auto kTxSpinTailMax = std::chrono::microseconds(500);
static const auto kTxSpinTailMargin = std::chrono::microseconds(5);
// A measured sleep that overshot by more than the tail sets it to that
// overshoot plus the margin. A shorter one moves it 1/kTxSpinTailGain of the
// way down. Each wait too short to sleep shortens it by 1/kTxSpinTailDecay,
// since a tail longer than the gap never measures again.
static const long long kTxSpinTailGain = 64;
static const long long kTxSpinTailDecay = 64;
#ifdef __linux__
static const unsigned long kTxTimerSlackNs = 1;
#endif
static const long kRxSocketTimeoutUs = 100000;
static const auto kTxWindowPollInterval = std::chrono::microseconds(200);
// A window wait this long is logged.
static const long long kTxWindowWaitLogUs = 10000;
// How long before its timestamp a packet must reach the board.
static const double kTxPacketLeadSeconds = 1e-3;
static const int64_t kTxMarginLogIntervalMs = 10000;
// Largest drift assumed between the board and host clocks.
static const double kBoardClockDriftPpm = 100.0;
static const int64_t kLibraryThreadCheckNs = 5000000000;
static const double kNsPerSecondF = 1e9;
static const double kUsPerSecondF = 1e6;
static const double kTxStartupDiagnosticSeconds = 0.2;
// How far ahead of the current hardware time an untimed transmit burst starts,
// so its first packet is not late when it reaches the board.
static const long long kTxUntimedLeadNs = 10000000;
// The same for a UHD program's burst that began at a set time and has fallen behind.
// Shorter, because the program may have sent the next ones already, and what goes on
// for longer covers them. Leaves the network some time beyond kTxPacketLeadSeconds.
static const long long kTxGoOnLeadNs = 2500000;
static const auto kTxEndBurstDrainTimeout = std::chrono::seconds(1);
// How much longer to wait for the status report that says the burst has played.
static const auto kTxEndBurstReportDelay = std::chrono::milliseconds(50);
// How long deactivating a stream may wait for room to send the end of its burst.
static const long kTxDeactivateEndTimeoutUs = 100000;
// How long a transmit stream stays parked after an end of burst before the
// module mutes TX and stops it. osmo-trx resynchronizes by ending a burst and
// starting the next about 30 chunks later, well inside this.
static const auto kTxParkedStopDelay = std::chrono::milliseconds(500);
// Longest a parked stream waits for a queued burst whose time is still ahead.
static const auto kTxParkedMaxWait = std::chrono::hours(1);
// How long a running transmit stream may go without a write while the board
// reports underruns before the module parks it. Ends the underrun reports of a
// client that is shutting down without closing its stream.
static const int64_t kTxStarvedStopDelayMs = 1000;
// How long a report of late packets counts. Reports that arrive this soon after a
// burst was moved are about packets sent before that.
static const int64_t kTxLateReportMs = 100;
// How often a late packet is sent, for the board to report it.
static const auto kTxLateReportInterval = std::chrono::milliseconds(10);
static const char *const kUhdWireArg = "WIRE";
// Longest that closing a stream of a UHD program waits for its queue to play. A full
// transmit window lasts this long at the lowest sample rate.
static const auto kTxClosePlayOutLimit = std::chrono::seconds(60);

PlutoSkyStream::~PlutoSkyStream()
{
    if (txSocket >= 0)
    {
        ::close(txSocket);
        txSocket = -1;
    }
}

// SoapySDR's conversion divides by the rate, which is zero until the board has a
// valid one.
static long long ticksToNs(const long long ticks, const uint32_t tickRateHz)
{
    return tickRateHz == 0 ? 0 : SoapySDR::ticksToTimeNs(ticks, tickRateHz);
}

static int64_t steadyMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::steady_clock::now().time_since_epoch())
        .count();
}

// The wait a caller asks for, limited to a day either way. Programs pass huge
// values for "wait for ever", which overflow when they are added to the clock.
static std::chrono::microseconds callerTimeout(const long timeoutUs)
{
    const std::chrono::microseconds limit = std::chrono::hours(24);
    return std::max(-limit, std::min(limit, std::chrono::microseconds(timeoutUs)));
}

// SoapyUHD passes UHD's otw_format as WIRE. sc16 is UHD's default and selects
// none of the wire packings, so it keeps the default wire format.
static bool wireFormatFromUhd(const std::string &otw, std::string &wireName)
{
    if (otw == "sc16") return true;
    if (otw == "sc12") { wireName = "cs12"; return true; }
    if (otw == "sc8") { wireName = "cs8"; return true; }
    WireFormat known;
    if (wireFormatFromName(otw, known)) { wireName = otw; return true; }
    return false;
}

// The control connection resolves host names, the data path takes IPv4 only.
static in_addr parseBoardAddress(const std::string &addr, const char *use)
{
    in_addr board{};
    if (::inet_pton(AF_INET, addr.c_str(), &board) != 1)
        throw std::runtime_error(std::string("plutosky: invalid board address for ") + use + ": "
                                 + addr);
    return board;
}

RxSocket::RxSocket(const std::string &boardAddr)
{
    boardAddress_ = parseBoardAddress(boardAddr, "receive").s_addr;
    boardAddrText_ = boardAddr;

    sock_ = ::socket(AF_INET, SOCK_DGRAM, 0);
    if (sock_ < 0) throw std::runtime_error("plutosky: cannot create a data socket");

    int bufferBytes = kRxSocketBufferBytes;
    ::setsockopt(sock_, SOL_SOCKET, SO_RCVBUF, &bufferBytes, sizeof(bufferBytes));
    socklen_t bufferLength = sizeof(bufferBytes);
    if (::getsockopt(sock_, SOL_SOCKET, SO_RCVBUF, &bufferBytes, &bufferLength) == 0)
    {
        const std::string warning = receiveBufferWarning(kRxSocketBufferBytes, bufferBytes);
        if (!warning.empty()) SoapySDR::log(SOAPY_SDR_WARNING, warning);
    }

    // shutdown() need not wake recv() on an unconnected UDP socket.
    timeval receiveTimeout{};
    receiveTimeout.tv_usec = kRxSocketTimeoutUs;
    if (::setsockopt(sock_, SOL_SOCKET, SO_RCVTIMEO,
                     &receiveTimeout, sizeof(receiveTimeout)) != 0)
    {
        ::close(sock_);
        throw std::runtime_error("plutosky: cannot set receive socket timeout");
    }

    sockaddr_in local;
    std::memset(&local, 0, sizeof(local));
    local.sin_family = AF_INET;
    local.sin_addr.s_addr = htonl(INADDR_ANY);
    local.sin_port = 0;
    if (::bind(sock_, reinterpret_cast<sockaddr *>(&local), sizeof(local)) != 0)
    {
        ::close(sock_);
        throw std::runtime_error("plutosky: cannot bind the data socket");
    }
    socklen_t length = sizeof(local);
    ::getsockname(sock_, reinterpret_cast<sockaddr *>(&local), &length);
    port_ = ntohs(local.sin_port);

    running_ = true;
    thread_ = std::thread(&RxSocket::loop, this);
}

RxSocket::~RxSocket()
{
    running_ = false;
    if (sock_ >= 0) ::shutdown(sock_, SHUT_RDWR);
    if (thread_.joinable()) thread_.join();
    if (sock_ >= 0) ::close(sock_);
}

void RxSocket::registerStream(int64_t streamId, std::shared_ptr<PlutoSkyStream> stream)
{
    std::lock_guard<std::mutex> lock(mutex_);
    streams_[streamId] = std::move(stream);
}

void RxSocket::unregisterStream(const PlutoSkyStream &stream)
{
    std::lock_guard<std::mutex> lock(mutex_);
    // After a restart the daemon gives out the same ids again, so the id can
    // belong to a newer stream by now.
    const auto it = streams_.find(stream.streamId);
    if (it != streams_.end() && it->second.get() == &stream) streams_.erase(it);
}

void RxSocket::sendHello(const std::string &addr, int dataPort, int64_t streamId,
                         uint16_t packetClass)
{
    uint8_t datagram[kVitaHeaderBytes];
    writePacketHeader(datagram, static_cast<uint32_t>(streamId), packetClass, 0, 0, 0, false);

    sockaddr_in dest;
    std::memset(&dest, 0, sizeof(dest));
    dest.sin_family = AF_INET;
    dest.sin_port = htons(static_cast<uint16_t>(dataPort));
    if (::inet_pton(AF_INET, addr.c_str(), &dest.sin_addr) != 1) return;
    ::sendto(sock_, datagram, sizeof(datagram), 0, reinterpret_cast<sockaddr *>(&dest),
             sizeof(dest));
}

void RxSocket::loop()
{
    std::vector<uint8_t> buffer(kMaxDatagramBytes);
    while (running_)
    {
        sockaddr_in from;
        socklen_t fromLen = sizeof(from);
        const ssize_t got = ::recvfrom(sock_, buffer.data(), buffer.size(), 0,
                                       reinterpret_cast<sockaddr *>(&from), &fromLen);
        if (got <= 0)
        {
            if (!running_) break;
            continue;
        }
        // Parse and look up the stream first so a rejected source can be
        // attributed to a stream. Unknown streams, malformed packets and other
        // protocols stay silent.
        PacketHeader header;
        if (!parsePacket(buffer.data(), static_cast<size_t>(got), header)) continue;
        if (header.packetType != kPacketTypeData) continue;

        std::shared_ptr<PlutoSkyStream> stream;
        {
            std::lock_guard<std::mutex> lock(mutex_);
            const auto it = streams_.find(static_cast<int64_t>(header.streamId));
            if (it == streams_.end()) continue;
            stream = it->second;
        }

        // Only the board's frames for a stream's data port belong on this
        // socket; ignore anything else another host may send to it. Log the
        // first source rejected for each stream, so a NAT, a board with several
        // addresses or a wrong addr= does not lose frames silently.
        if (from.sin_family != AF_INET || from.sin_addr.s_addr != boardAddress_
            || from.sin_port != htons(static_cast<uint16_t>(stream->dataPort)))
        {
            if (!stream->sourceFilterLogged.exchange(true, std::memory_order_relaxed))
            {
                char observedAddress[INET_ADDRSTRLEN] = "?";
                std::string observed;
                if (from.sin_family == AF_INET)
                {
                    ::inet_ntop(AF_INET, &from.sin_addr, observedAddress,
                                sizeof(observedAddress));
                    observed = std::string(observedAddress) + ":"
                             + std::to_string(ntohs(from.sin_port));
                }
                else
                {
                    observed = "address family " + std::to_string(from.sin_family);
                }
                SoapySDR::logf(
                    SOAPY_SDR_WARNING,
                    "plutosky: RX stream %lld (data port %d) dropped a frame from %s; "
                    "expected the board at %s:%d (later dropped sources for this "
                    "stream are not logged)",
                    static_cast<long long>(stream->streamId), stream->dataPort,
                    observed.c_str(), boardAddrText_.c_str(), stream->dataPort);
            }
            continue;
        }

        WireFormat wire = WireFormat::Cs12;
        if (!wireFormatFromPacketClass(header.packetClass, wire)) continue;
        if (wire != stream->wire) continue;

        std::lock_guard<std::mutex> lock(stream->mutex);
        if (!stream->accepting) continue;
        if (header.payloadBytes == 0) continue;
        if (stream->leftovers.isLeftover(header.ticks, steadyNs())) continue;
        if (stream->queue.size() >= stream->queueLimit)
        {
            stream->queueOverflowed = true;
            continue;
        }

        // The payload is padded to a whole word, and in cs12 and cs8 those pad
        // bytes are indistinguishable from a sample, so a full packet is capped
        // at the count the daemon negotiated.
        RxPacket packet;
        packet.ticks = header.ticks;
        packet.samples = samplesInPayload(wire, header.payloadBytes);
        if (packet.samples > stream->samplesPerPacket) packet.samples = stream->samplesPerPacket;
        packet.endOfBurst = header.endOfBurst;
        packet.payload.assign(header.payload, header.payload + header.payloadBytes);
        bool stepped = stream->haveNextTicks && packet.ticks != stream->nextTicks;
        if (stepped && stream->clockStepsExpected > 0 && steadyNs() < stream->clockStepUntilNs)
        {
            stepped = false;
            stream->clockStepsExpected--;
        }
        packet.afterLoss = stepped || stream->queueOverflowed;
        stream->queueOverflowed = false;
        stream->haveNextTicks = true;
        stream->nextTicks = packet.ticks
            + packet.samples / stream->channels.size() * stream->rxTicksPerSample;
        stream->queue.push_back(std::move(packet));
        stream->cv.notify_one();
    }
}

RxSocket &SoapyPlutoSky::rxSocket()
{
    if (!rxSocket_) rxSocket_.reset(new RxSocket(control_->addr()));
    return *rxSocket_;
}

std::shared_ptr<PlutoSkyStream> SoapyPlutoSky::lookup(int64_t streamId)
{
    // A stream whose session was lost can have the id of a newer one, because a
    // restarted daemon gives out the same ids again.
    std::lock_guard<std::mutex> lock(streamsMutex_);
    for (const auto &stream : streams_)
        if (stream->streamId == streamId && !stream->sessionLost.load()) return stream;
    return nullptr;
}

void SoapyPlutoSky::forgetStream(const PlutoSkyStream &stream)
{
    if (stream.direction == SOAPY_SDR_RX && rxSocket_) rxSocket_->unregisterStream(stream);
    std::lock_guard<std::mutex> lock(streamsMutex_);
    streams_.erase(std::remove_if(streams_.begin(), streams_.end(),
                                  [&stream](const std::shared_ptr<PlutoSkyStream> &entry) {
                                      return entry.get() == &stream;
                                  }),
                   streams_.end());
}

void SoapyPlutoSky::pushStatus(PlutoSkyStream *stream, int code, int flags, long long timeNs)
{
    std::lock_guard<std::mutex> lock(stream->statusMutex);
    const size_t limit = uhdCompatibility_ ? kMaxUhdStatusItems : kMaxStatusItems;
    // SoapyUHD passes on one channel of an event, and UHD programs count one
    // acknowledgement for each channel of a burst.
    const bool perChannel = uhdCompatibility_ && (flags & SOAPY_SDR_END_BURST) != 0;
    const size_t count = perChannel ? stream->channels.size() : 1;
    for (size_t ch = 0; ch < count; ch++)
    {
        if (stream->status.size() >= limit) stream->status.pop_front();
        StatusItem item;
        item.code = code;
        item.flags = flags;
        item.timeNs = timeNs;
        item.chanMask = perChannel ? size_t(1) << ch : 0;
        stream->status.push_back(item);
    }
    stream->statusCv.notify_all();
}

void SoapyPlutoSky::onStatus(const plutosky::v1::StatusTick &tick)
{
    const int64_t nowNs = steadyNs();
    const SampleRates rates = ratesSnapshot();
    if (!updateBoardClockOffset(tick.ticks(), nowNs))
    {
        // This report is from before the clock was changed and counts in the
        // old time. Its counters are cumulative, so the next one makes up for
        // them, but an error is reported only once.
        for (const auto &status : tick.streams())
            if (!status.error().empty()) onStreamStatus(status, tick.ticks(), rates);
        return;
    }
    statusHostNs_.store(nowNs);
    statusTicks_.store(tick.ticks());
    // The host may promote the module's threads after the device opens, so
    // the check repeats rather than running once.
    if (nowNs - libraryThreadCheckNs_ >= kLibraryThreadCheckNs)
    {
        libraryThreadCheckNs_ = nowNs;
        const size_t restored = control_->restoreLibraryThreadPolicy();
        if (restored != 0)
        {
            SoapySDR::logf(SOAPY_SDR_INFO,
                           "plutosky: returned %zu gRPC threads to the standard scheduling policy",
                           restored);
        }
    }
    for (const auto &status : tick.streams()) onStreamStatus(status, tick.ticks(), rates);
}

// The board time estimate runs behind by the status message's transit time,
// so the margin reads high by that much.
// Board time from the latest status tick plus the host time since it
// arrived. It runs behind by the status message's transit time.
// Each status tick gives the board time minus the host time it arrived at.
// Ticks held up on the way read low, so the largest recent offset is the
// least delayed. It decays at kBoardClockDriftPpm so the estimate follows the
// drift between the two clocks. Returns false for a tick read before the board's
// clock was changed.
bool SoapyPlutoSky::updateBoardClockOffset(uint64_t boardTicks, int64_t hostNs)
{
    std::lock_guard<std::mutex> lock(boardClockMutex_);
    const double tickRate = ratesSnapshot().tickRateHz;
    if (tickRate <= 0.0) return true;
    const double sample = static_cast<double>(boardTicks) - hostNs * tickRate / kNsPerSecondF;
    if (hostNs < boardOffsetLimitUntilNs_ && sample > boardOffsetLimitTicks_) return false;
    const int64_t lastNs = boardOffsetHostNs_.load();
    double best = sample;
    if (lastNs != 0)
    {
        const double decay = (hostNs - lastNs) * kBoardClockDriftPpm * 1e-6 * tickRate
                           / kNsPerSecondF;
        best = std::max(sample, boardOffsetTicks_.load() - decay);
    }
    boardOffsetTicks_.store(best);
    boardOffsetHostNs_.store(hostNs);
    return true;
}

bool SoapyPlutoSky::estimateBoardTicks(const SampleRates &rates, double &ticks) const
{
    const int64_t hostNs = statusHostNs_.load();
    const double tickRate = rates.tickRateHz;
    if (hostNs == 0 || boardOffsetHostNs_.load() == 0 || tickRate <= 0.0) return false;
    ticks = steadyNs() * tickRate / kNsPerSecondF + boardOffsetTicks_.load();
    return true;
}

// Leaves the limit on late status ticks in force, for when the clock is changed
// again while one from before the last change is still on its way.
void SoapyPlutoSky::forgetBoardTimeEstimate()
{
    std::lock_guard<std::mutex> lock(boardClockMutex_);
    statusHostNs_.store(0);
    boardOffsetHostNs_.store(0);
}

// Starts the estimate again after the board's clock was changed, from the time
// the board gave in answer to a request made at askedNs. A status tick read
// before the change can still arrive. If the clock went back, that tick would
// look like the least delayed one and hold the estimate at the old time. The
// board read its answer after it was asked, which bounds the true offset.
void SoapyPlutoSky::restartBoardTimeEstimate(const int64_t askedNs, const uint64_t boardTicks)
{
    std::lock_guard<std::mutex> lock(boardClockMutex_);
    const double tickRate = ratesSnapshot().tickRateHz;
    if (tickRate <= 0.0) return;
    const int64_t nowNs = steadyNs();
    const double ticks = static_cast<double>(boardTicks);
    boardOffsetLimitTicks_ = ticks - askedNs * tickRate / kNsPerSecondF
                           + kBoardClockSlackSeconds * tickRate;
    boardOffsetLimitUntilNs_ = nowNs + kBoardClockSettleNs;
    boardOffsetTicks_.store(ticks - nowNs * tickRate / kNsPerSecondF);
    boardOffsetHostNs_.store(nowNs);
    statusHostNs_.store(nowNs);
}

// Starts the estimate again from the board's clock as it is now. If the clock
// cannot be read, that is left to the next status report. Given a receive stream
// that is about to start, no sooner than startTicks, or 0 to start at once, it also
// tells the stream when that was, so that the rest of its last run can be told from
// the next.
void SoapyPlutoSky::readBoardTime(PlutoSkyStream *starting, const uint64_t startTicks)
{
    try
    {
        std::lock_guard<std::mutex> clock(clockRequestMutex_);
        const int64_t askedNs = steadyNs();
        const uint64_t boardTicks = control_->hardwareTime();
        restartBoardTimeEstimate(askedNs, boardTicks);
        if (starting == nullptr) return;
        // Within clockRequestMutex_, so that a change of the clock on another
        // thread comes either before the reading or after this.
        std::lock_guard<std::mutex> lock(starting->mutex);
        starting->leftovers.begin(startTicks, boardTicks, askedNs, ratesSnapshot().tickRateHz);
    }
    catch (const std::exception &error)
    {
        forgetBoardTimeEstimate();
        if (starting != nullptr)
        {
            std::lock_guard<std::mutex> lock(starting->mutex);
            starting->leftovers.forget();
        }
        SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: reading the board's clock failed: %s",
                       error.what());
    }
}

void SoapyPlutoSky::recordSendMargin(PlutoSkyStream *stream, const SampleRates &rates)
{
    double boardTicks = 0.0;
    if (!estimateBoardTicks(rates, boardTicks)) return;
    const auto marginUs = static_cast<int64_t>(
        (static_cast<double>(stream->txTicks) - boardTicks) * kUsPerSecondF / rates.tickRateHz);
    if (marginUs < stream->txMinMarginUs.load()) stream->txMinMarginUs.store(marginUs);
}

// Takes the bursts whose last sample has played and returns their acks. The
// board counts a packet as consumed when it has read it into its sample buffer,
// up to 65536 samples before it plays, so the time decides as well.
std::vector<StatusItem> SoapyPlutoSky::takePlayedBursts(PlutoSkyStream *stream,
                                                        const uint64_t consumed,
                                                        const uint64_t ticks,
                                                        const SampleRates &rates)
{
    std::vector<StatusItem> acks;
    std::lock_guard<std::mutex> lock(stream->statusMutex);
    while (!stream->burstEnds.empty() && stream->burstEnds.front().consumed <= consumed
           && stream->burstEnds.front().endTicks + rates.txDelayTicks <= ticks)
    {
        StatusItem ack;
        ack.flags = SOAPY_SDR_HAS_TIME | SOAPY_SDR_END_BURST;
        ack.timeNs = ticksToNs(
            static_cast<long long>(stream->burstEnds.front().endTicks + rates.txDelayTicks),
            rates.tickRateHz);
        acks.push_back(ack);
        stream->burstEnds.pop_front();
    }
    return acks;
}

void SoapyPlutoSky::onStreamStatus(const plutosky::v1::StreamStatus &status, const uint64_t ticks,
                                   const SampleRates &rates)
{
    const std::shared_ptr<PlutoSkyStream> stream =
        lookup(static_cast<int64_t>(status.stream_id()));
    if (stream == nullptr) return;

    if (!status.error().empty())
    {
        SoapySDR::logf(SOAPY_SDR_ERROR, "plutosky: stream %u stopped: %s", status.stream_id(),
                       status.error().c_str());
        const bool lastRun = steadyNs() - stream->startedHostNs.load() < kBoardClockSettleNs
                          && ticks < stream->startedTicks.load();
        // First, so that it is there when a reader sees that the stream failed.
        pushStatus(stream.get(), SOAPY_SDR_STREAM_ERROR, 0, 0);
        if (!lastRun)
        {
            {
                std::lock_guard<std::mutex> lock(stream->mutex);
                stream->failed.store(true);
            }
            stream->cv.notify_all();
            // For those that wait for a burst to end and have just looked.
            { std::lock_guard<std::mutex> lock(stream->statusMutex); }
            stream->statusCv.notify_all();
        }
        return;
    }

    const long long timeNs =
        ticksToNs(static_cast<long long>(ticks), rates.tickRateHz);
    const uint64_t consumed = status.consumed();
    stream->consumedTicks.store(consumed);

    const uint64_t late = status.late();
    const uint64_t underrun = status.underrun();
    const uint64_t overflow = status.overflow();
    const uint64_t gaps = status.gaps();

    const std::vector<StatusItem> acks = takePlayedBursts(stream.get(), consumed, ticks, rates);
    std::vector<StatusItem> items;
    {
        std::lock_guard<std::mutex> lock(stream->statusMutex);

        uint64_t folded = 0;
        const int64_t nowMs = steadyMs();
        const int64_t minMarginUs = stream->txMinMarginUs.load();
        const std::string marginText = minMarginUs == std::numeric_limits<int64_t>::max()
            ? std::string("n/a") : std::to_string(minMarginUs);
        if (stream->direction == SOAPY_SDR_TX &&
            (late > stream->lastLate || underrun > stream->lastUnderrun) &&
            stream->timingLog.due(nowMs, folded))
        {
            const uint64_t firstTick = stream->txFirstTick.load();
            const double elapsedMs = firstTick && ticks >= firstTick
                ? 1000.0 * (ticks - firstTick) / rates.tickRateHz : -1.0;
            SoapySDR::logf(SOAPY_SDR_WARNING,
                           "plutosky: TX timing status late=%llu underrun=%llu elapsed_ms=%.3f "
                           "min_send_margin_us=%s (%llu reports folded)",
                           static_cast<unsigned long long>(late),
                           static_cast<unsigned long long>(underrun), elapsedMs,
                           marginText.c_str(), static_cast<unsigned long long>(folded));
        }
        if (stream->direction == SOAPY_SDR_TX && stream->running &&
            nowMs - stream->txMarginLogMs >= kTxMarginLogIntervalMs)
        {
            if (stream->txMarginLogMs != 0)
            {
                SoapySDR::logf(SOAPY_SDR_DEBUG,
                               "plutosky: TX stream %lld min_send_margin_us=%s spin_us=%lld over "
                               "%lld ms",
                               static_cast<long long>(stream->streamId), marginText.c_str(),
                               static_cast<long long>(stream->txSpinTailNs.load() / 1000),
                               static_cast<long long>(nowMs - stream->txMarginLogMs));
            }
            stream->txMarginLogMs = nowMs;
            stream->txMinMarginUs.store(std::numeric_limits<int64_t>::max());
        }

        if (stream->direction == SOAPY_SDR_TX && stream->running &&
            !stream->txStarvedStop.load() &&
            txStarved(nowMs, stream->txLastWriteMs.load(), underrun > stream->lastUnderrun,
                      kTxStarvedStopDelayMs))
        {
            // This runs on the control session thread, which must never wait
            // on a lock held across a control request. The next report retries.
            std::unique_lock<std::mutex> park(stream->parkMutex, std::try_to_lock);
            if (park.owns_lock() && !stream->closing)
            {
                SoapySDR::logf(SOAPY_SDR_WARNING,
                               "plutosky: TX stream %lld has had no write for %lld ms while "
                               "underrunning, stopping it until the next write",
                               static_cast<long long>(stream->streamId),
                               static_cast<long long>(nowMs - stream->txLastWriteMs.load()));
                stream->txStarvedStop.store(true);
                parkTxStreamLocked(stream.get());
            }
        }

        // The counters are cumulative from the last start_stream, and
        // startDaemonStream resets the baseline to zero, so the first event of
        // a run is compared against zero like any other.
        StatusItem item;
        item.flags = SOAPY_SDR_HAS_TIME;
        item.timeNs = timeNs;
        if (late > stream->lastLate)
        {
            stream->txLateReportMs.store(nowMs);
            stream->txLateCount.store(late);
            item.code = SOAPY_SDR_TIME_ERROR;
            items.push_back(item);
        }
        const bool ranOut = underrun > stream->lastUnderrun;
        // The board counts on for as long as it has no samples, which a USRP
        // reports once.
        const bool same = stream->underflowTold && stream->underflowConsumed == consumed;
        const bool known =
            uhdCompatibility_ && (same || stream->reportTicks < stream->gapEndTicks);
        if (ranOut && !known)
        {
            item.code = SOAPY_SDR_UNDERFLOW;
            items.push_back(item);
            stream->underflowTicks = ticks;
        }
        stream->underflowTold = ranOut && (!known || same);
        stream->underflowConsumed = consumed;
        stream->reportTicks = ticks;
        if (overflow > stream->lastOverflow || gaps > stream->lastGaps)
        {
            if (stream->lossLog.due(nowMs, folded))
            {
                SoapySDR::logf(SOAPY_SDR_INFO,
                               "plutosky: stream %lld loss status: overflow=%llu gaps=%llu "
                               "(%llu reports folded)",
                               static_cast<long long>(stream->streamId),
                               static_cast<unsigned long long>(overflow),
                               static_cast<unsigned long long>(gaps),
                               static_cast<unsigned long long>(folded));
            }
            item.code = stream->direction == SOAPY_SDR_TX ? SOAPY_SDR_UNDERFLOW
                                                           : SOAPY_SDR_OVERFLOW;
            items.push_back(item);
        }
        stream->lastLate = late;
        stream->lastUnderrun = underrun;
        stream->lastOverflow = overflow;
        stream->lastGaps = gaps;
        // A UHD program may read one event for each burst, and has to learn then
        // that the burst was late.
        items.insert(uhdCompatibility_ ? items.end() : items.begin(), acks.begin(), acks.end());
    }
    for (const auto &item : items) pushStatus(stream.get(), item.code, item.flags, item.timeNs);
}

void SoapyPlutoSky::onSessionLost()
{
    SoapySDR::log(SOAPY_SDR_ERROR,
                  "plutosky: control session lost; open streams are no longer valid");
    std::vector<std::shared_ptr<PlutoSkyStream>> streams;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        streams = streams_;
    }
    for (const auto &stream : streams)
    {
        stream->running.store(false);
        {
            std::lock_guard<std::mutex> lock(stream->mutex);
            stream->sessionLost.store(true);
        }
        stream->cv.notify_all();
        {
            std::lock_guard<std::mutex> lock(stream->statusMutex);
            stream->burstEnds.clear();
        }
        pushStatus(stream.get(), SOAPY_SDR_STREAM_ERROR, 0, 0);
    }
}

std::vector<std::string> SoapyPlutoSky::getStreamFormats(const int, const size_t) const
{
    std::vector<std::string> formats;
    formats.push_back(SOAPY_SDR_CF32);
    formats.push_back(SOAPY_SDR_CS16);
    formats.push_back(SOAPY_SDR_CS12);
    formats.push_back(SOAPY_SDR_CS8);
    return formats;
}

std::string SoapyPlutoSky::getNativeStreamFormat(const int direction, const size_t,
                                                 double &fullScale) const
{
    // Not every format goes with every wire format.
    HostFormat native = nativeHostFormat(defaultWire_);
    // SoapyRemote converts to the native format itself, and from CS16 to CS8 it
    // takes the low byte of each value.
    if (native == HostFormat::Cs8 && direction == SOAPY_SDR_TX) native = HostFormat::Cs16;
    if (native == HostFormat::Cs16) native = cs16Format_;
    fullScale = hostFullScale(native);
    return hostFormatName(native);
}

SoapySDR::ArgInfoList SoapyPlutoSky::getStreamArgsInfo(const int, const size_t) const
{
    SoapySDR::ArgInfoList args;

    SoapySDR::ArgInfo wire;
    wire.key = "wire";
    wire.name = "Wire format";
    wire.description = "Sample packing on the network";
    wire.type = SoapySDR::ArgInfo::STRING;
    wire.value = wireFormatName(defaultWire_);
    for (const auto &name : wireFormats_) wire.options.push_back(name);
    args.push_back(wire);

    SoapySDR::ArgInfo mtu;
    mtu.key = "mtu";
    mtu.name = "MTU";
    mtu.description = "Ethernet frame size the packetizer builds for";
    mtu.type = SoapySDR::ArgInfo::INT;
    mtu.value = std::to_string(defaultMtu_);
    for (const auto value : mtus_) mtu.options.push_back(std::to_string(value));
    args.push_back(mtu);

    SoapySDR::ArgInfo depth;
    depth.key = "rx_queue";
    depth.name = "Receive queue";
    depth.description = "Packets buffered per stream before new data is dropped";
    depth.type = SoapySDR::ArgInfo::INT;
    depth.value = std::to_string(defaultRxQueuePackets_);
    args.push_back(depth);

    SoapySDR::ArgInfo pace;
    pace.key = "duplex_tx_rate_limit_sps";
    pace.name = "Duplex TX send-rate limit";
    pace.description = "Maximum TX packet send rate in samples per second while RX is active. "
                       "Unset selects 10 MS/s. No limit is lower than the sample rate";
    pace.type = SoapySDR::ArgInfo::FLOAT;
    // Always publish a concrete default: a FLOAT argument with no value reads
    // back as 0, which is not a valid rate limit. The 10 MS/s default means the
    // same thing as "unset" (see TxPacer::duplexRateLimit).
    pace.value = std::to_string(duplexTxRateLimitSps_ == TxPacer::kRateLimitUnset
                                    ? TxPacer::kDefaultDuplexRateLimitSps
                                    : duplexTxRateLimitSps_);
    args.push_back(pace);

    SoapySDR::ArgInfo txOnlyLimit;
    txOnlyLimit.key = "tx_only_rate_limit_sps";
    txOnlyLimit.name = "TX-only send-rate limit";
    txOnlyLimit.description = "Maximum TX packet send rate in samples per second without active RX. "
                              "No limit is lower than the sample rate";
    txOnlyLimit.type = SoapySDR::ArgInfo::FLOAT;
    txOnlyLimit.value = std::to_string(txOnlyRateLimitSps_);
    args.push_back(txOnlyLimit);

    SoapySDR::ArgInfo scale;
    scale.key = kCs16ScaleArg;
    scale.name = "CS16 scale";
    scale.description = "Bits of a CS16 sample the 12-bit value fills, 16 when opened through UHD";
    scale.type = SoapySDR::ArgInfo::STRING;
    scale.value = cs16ScaleName(cs16Format_);
    scale.options.push_back(cs16ScaleName(HostFormat::Cs16));
    scale.options.push_back(cs16ScaleName(HostFormat::Cs16Msb));
    args.push_back(scale);

    return args;
}

SoapySDR::Kwargs SoapyPlutoSky::mergeStreamSettings(const int direction,
                                                   const SoapySDR::Kwargs &args) const
{
    SoapySDR::Kwargs merged = args;
    std::lock_guard<std::mutex> lock(streamSettingsMutex_);
    const auto byDirection = streamSettings_.find(direction);
    if (byDirection == streamSettings_.end()) return merged;
    for (const auto &entry : byDirection->second)
    {
        // An argument passed to setupStream is more specific than one a client
        // wrote through writeSetting, so it wins.
        if (merged.find(entry.first) == merged.end()) merged[entry.first] = entry.second;
    }
    return merged;
}

size_t SoapyPlutoSky::mtuArg(const SoapySDR::Kwargs &args, const size_t fallback) const
{
    const auto arg = args.find("mtu");
    const size_t mtu =
        arg == args.end() ? fallback : static_cast<size_t>(std::atoi(arg->second.c_str()));
    if (std::find(mtus_.begin(), mtus_.end(), mtu) == mtus_.end())
        throw std::runtime_error("plutosky: unsupported MTU " + std::to_string(mtu));
    return mtu;
}

size_t SoapyPlutoSky::rxQueueArg(const SoapySDR::Kwargs &args, const size_t fallback)
{
    const auto arg = args.find("rx_queue");
    const int depth = arg == args.end() ? 0 : std::atoi(arg->second.c_str());
    return depth > 0 ? static_cast<size_t>(depth) : fallback;
}

SoapySDR::Stream *SoapyPlutoSky::setupStream(const int direction, const std::string &format,
                                             const std::vector<size_t> &channels,
                                             const SoapySDR::Kwargs &givenArgs)
{
    // Undo a stream that fails to finish setting up: remove its registration,
    // close the daemon side if it was opened, and let the shared_ptr close the
    // host socket through ~PlutoSkyStream.
    struct SetupCleanup
    {
        SoapyPlutoSky *device;
        std::shared_ptr<PlutoSkyStream> stream;
        bool daemonOpened = false;
        bool registered = false;
        bool committed = false;

        SetupCleanup(SoapyPlutoSky *owner, std::shared_ptr<PlutoSkyStream> target)
            : device(owner), stream(std::move(target)) {}

        ~SetupCleanup()
        {
            if (committed) return;
            if (registered) device->forgetStream(*stream);
            if (daemonOpened)
            {
                try { device->control_->closeStream(stream->session, stream->streamId); }
                catch (const SessionLostError &) {}
                catch (const std::exception &error)
                {
                    SoapySDR::logf(SOAPY_SDR_WARNING,
                                   "plutosky: closing a stream after a failed setup failed: %s",
                                   error.what());
                }
            }
        }
    };

    const SoapySDR::Kwargs args = mergeStreamSettings(direction, givenArgs);
    const std::shared_ptr<PlutoSkyStream> stream(new PlutoSkyStream());
    stream->direction = direction;
    stream->channels = channels.empty() ? std::vector<size_t>(1, 0) : channels;

    if (stream->channels.size() > numChannels_)
    {
        throw std::runtime_error("plutosky: too many channels for this device");
    }
    // Packets always carry channel 0 first, and each channel once.
    if (std::adjacent_find(stream->channels.begin(), stream->channels.end(),
                           std::greater_equal<size_t>()) != stream->channels.end())
    {
        throw std::runtime_error("plutosky: the channels of a stream must be in ascending order, "
                                 "each one once");
    }

    std::string wireName = wireFormatName(defaultWire_);
    const auto uhdWireArg = args.find(kUhdWireArg);
    if (uhdWireArg != args.end() && !wireFormatFromUhd(uhdWireArg->second, wireName))
    {
        throw std::runtime_error("plutosky: no wire format for " + uhdWireArg->second);
    }
    const auto wireArg = args.find("wire");
    if (wireArg != args.end()) wireName = wireArg->second;
    if (!wireFormatFromName(wireName, stream->wire))
    {
        throw std::runtime_error("plutosky: unknown wire format " + wireName);
    }

    stream->mtu = mtuArg(args, defaultMtu_);
    stream->queueLimit = rxQueueArg(args, defaultRxQueuePackets_);

    // The two send-rate limits only pace transmit packets, so a receive stream
    // must not reject them, however a client filled them in.
    if (direction == SOAPY_SDR_TX)
    {
        stream->duplexTxRateLimitSps = duplexTxRateLimitSps_;
        stream->txOnlyRateLimitSps = txOnlyRateLimitSps_;
        if (args.count("tx_send_rate_multiplier") || args.count("tx_pace_headroom"))
            throw std::runtime_error("plutosky: TX send-rate multipliers are removed; use duplex_tx_rate_limit_sps");
        const auto rateLimitArg = args.find("duplex_tx_rate_limit_sps");
        if (rateLimitArg != args.end())
            stream->duplexTxRateLimitSps = TxPacer::parseRateLimit(rateLimitArg->second,
                                                                   "duplex_tx_rate_limit_sps");
        const auto txOnlyLimitArg = args.find("tx_only_rate_limit_sps");
        if (txOnlyLimitArg != args.end())
            stream->txOnlyRateLimitSps = TxPacer::parseRateLimit(txOnlyLimitArg->second,
                                                                  "tx_only_rate_limit_sps");
    }

    if (!hostFormatFromName(format, stream->host))
    {
        throw std::runtime_error("plutosky: unsupported stream format " + format);
    }
    if (stream->host == HostFormat::Cs16)
    {
        stream->host = cs16Format_;
        const auto scaleArg = args.find(kCs16ScaleArg);
        if (scaleArg != args.end() && !cs16FormatFromScale(scaleArg->second, stream->host))
        {
            throw std::runtime_error("plutosky: cs16_scale must be 12 or 16");
        }
    }
    if (!hostFormatAllowed(stream->wire, stream->host))
    {
        throw std::runtime_error("plutosky: format " + format + " is not available on wire format "
                                 + wireName);
    }

    std::string hostIp = control_->localAddress();
    int hostPort = 0;
    in_addr txBoardAddress{};
    if (direction == SOAPY_SDR_RX)
    {
        hostPort = rxSocket().port();
    }
    else
    {
        txBoardAddress = parseBoardAddress(control_->addr(), "transmit");
        stream->txSocket = ::socket(AF_INET, SOCK_DGRAM, 0);
        if (stream->txSocket < 0) throw std::runtime_error("plutosky: cannot create a data socket");
        sockaddr_in local;
        std::memset(&local, 0, sizeof(local));
        local.sin_family = AF_INET;
        local.sin_addr.s_addr = htonl(INADDR_ANY);
        if (::bind(stream->txSocket, reinterpret_cast<sockaddr *>(&local), sizeof(local)) != 0)
        {
            throw std::runtime_error("plutosky: cannot bind the data socket");
        }
        socklen_t length = sizeof(local);
        ::getsockname(stream->txSocket, reinterpret_cast<sockaddr *>(&local), &length);
        hostPort = ntohs(local.sin_port);
    }

    OpenStreamParams params;
    params.direction = protoDirection(direction);
    params.channels = stream->channels;
    params.format = wireName;
    params.mtu = stream->mtu;
    params.hostIp = hostIp;
    params.hostPort = hostPort;

    const OpenedStream opened = control_->openStream(params);
    SetupCleanup cleanup(this, stream);
    stream->streamId = opened.streamId;
    stream->session = opened.session;
    cleanup.daemonOpened = true;
    stream->dataPort = opened.dataPort;
    stream->samplesPerPacket = opened.samplesPerPacket;
    stream->window = opened.window;
    if (stream->samplesPerPacket == 0)
    {
        stream->samplesPerPacket = samplesPerPacket(stream->wire, stream->mtu);
    }
    if (!packetSizeValid(stream->wire, stream->channels.size(), stream->mtu,
                         stream->samplesPerPacket))
    {
        throw std::runtime_error("plutosky: the daemon's packet size of "
                                 + std::to_string(stream->samplesPerPacket)
                                 + " samples is not possible for " + wireName);
    }
    stream->elemsPerPacket = stream->samplesPerPacket / stream->channels.size();

    stream->staging.resize(stream->samplesPerPacket + kBfp8BlockSamples);
    stream->packet.resize(packetBytes(payloadBytesFor(stream->wire, stream->samplesPerPacket), true));

    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        streams_.push_back(stream);
    }
    cleanup.registered = true;
    // A session lost before that did not mark this stream.
    if (!control_->sessionOpen(stream->session))
        throw std::runtime_error("plutosky: the control session was lost while the stream was "
                                 "set up; try again");

    // The daemon learns the host MAC from this datagram before it builds the header
    // template, so it must go out before the first start_stream.
    if (direction == SOAPY_SDR_RX)
    {
        rxSocket().registerStream(stream->streamId, stream);
        rxSocket().sendHello(control_->addr(), stream->dataPort, stream->streamId,
                             packetClassOf(stream->wire));
    }
    else
    {
        uint8_t hello[kVitaHeaderBytes];
        writePacketHeader(hello, static_cast<uint32_t>(stream->streamId),
                          packetClassOf(stream->wire), 0, 0, 0, false);
        sockaddr_in dest;
        std::memset(&dest, 0, sizeof(dest));
        dest.sin_family = AF_INET;
        dest.sin_port = htons(static_cast<uint16_t>(stream->dataPort));
        dest.sin_addr = txBoardAddress;
        ::connect(stream->txSocket, reinterpret_cast<sockaddr *>(&dest), sizeof(dest));
        ::send(stream->txSocket, hello, sizeof(hello), 0);
    }

    cleanup.committed = true;
    return reinterpret_cast<SoapySDR::Stream *>(stream.get());
}

void SoapyPlutoSky::closeStream(SoapySDR::Stream *handle)
{
    PlutoSkyStream *raw = reinterpret_cast<PlutoSkyStream *>(handle);
    if (raw == nullptr) return;
    std::shared_ptr<PlutoSkyStream> stream;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        for (const auto &entry : streams_)
            if (entry.get() == raw) stream = entry;
    }
    if (!stream) return;
    playOutQueuedBursts(stream.get());
    // Closing discards what is queued, so it does not end an open burst first.
    discardQueuedBursts(stream.get());
    // The handle is gone after this call, so nothing the board does or does not
    // answer may keep the stream from closing here.
    const auto attempt = [&stream](const std::function<void()> &stop) {
        try { stop(); }
        catch (const std::exception &error)
        {
            SoapySDR::logf(SOAPY_SDR_ERROR,
                           "plutosky: stopping stream %lld to close it failed: %s",
                           static_cast<long long>(stream->streamId), error.what());
        }
    };
    if (stream->active) attempt([&] { parkOrStopStream(stream.get()); });
    {
        std::lock_guard<std::mutex> park(stream->parkMutex);
        stream->closing = true;
        stream->parked = false;
    }
    stream->parkCv.notify_all();
    if (stream->parkThread.joinable()) stream->parkThread.join();
    attempt([&] { stopDaemonStream(stream.get()); });

    forgetStream(*stream);

    try
    {
        control_->closeStream(stream->session, stream->streamId);
    }
    catch (const SessionLostError &) {}
    catch (const std::exception &error)
    {
        SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: close_stream failed: %s", error.what());
    }

    // The shared_ptr releases the stream here. Threads that still hold a
    // reference keep it alive until they finish.
}

// A UHD program lets go of its streamer right after its last samples and expects
// them to be transmitted all the same. SoapyUHD has ended the burst by then.
void SoapyPlutoSky::playOutQueuedBursts(PlutoSkyStream *stream)
{
    if (!uhdCompatibility_ || stream->direction != SOAPY_SDR_TX || !stream->running
        || stream->txBurstOpen)
        return;
    const auto played = queuedBurstsEnd(stream);
    const auto limit = std::chrono::steady_clock::now() + kTxClosePlayOutLimit;
    if (played > limit)
        SoapySDR::logf(SOAPY_SDR_WARNING,
                       "plutosky: closing TX stream %lld drops what it has queued for later than "
                       "%lld s from now",
                       static_cast<long long>(stream->streamId),
                       static_cast<long long>(kTxClosePlayOutLimit.count()));
    std::unique_lock<std::mutex> lock(stream->statusMutex);
    stream->statusCv.wait_until(lock, std::min(played, limit) + kTxEndBurstReportDelay, [stream] {
        return stream->burstEnds.empty() || stream->failed || stream->sessionLost;
    });
}

size_t SoapyPlutoSky::getStreamMTU(SoapySDR::Stream *handle) const
{
    const PlutoSkyStream *stream = reinterpret_cast<const PlutoSkyStream *>(handle);
    return stream->elemsPerPacket;
}

void SoapyPlutoSky::startDaemonStream(PlutoSkyStream *stream, const bool timed,
                                      const uint64_t atTicks)
{
    // The estimate runs behind the board's clock, never ahead of it.
    double boardTicks = 0.0;
    const bool known = estimateBoardTicks(ratesSnapshot(), boardTicks) && boardTicks > 0.0;
    stream->startedTicks.store(known ? static_cast<uint64_t>(boardTicks) : 0);
    stream->startedHostNs.store(steadyNs());
    stream->failed.store(false);
    control_->startStream(stream->session, stream->streamId, timed, atTicks);
    stream->stopFailed = false;
    stream->running = true;
    std::lock_guard<std::mutex> lock(stream->statusMutex);
    stream->burstEnds.clear();
    stream->lastLate = 0;
    stream->lastUnderrun = 0;
    stream->lastOverflow = 0;
    stream->lastGaps = 0;
    stream->underflowTold = false;
    stream->underflowTicks = stream->gapEndTicks = stream->reportTicks = 0;
}

void SoapyPlutoSky::stopDaemonStream(PlutoSkyStream *stream)
{
    // A stream ends with its session, and the client knows of that before the stream.
    if (!control_->sessionOpen(stream->session)) return;
    if (!stream->running && !stream->stopFailed) return;
    std::exception_ptr muteError;
    if (stream->direction == SOAPY_SDR_TX)
    {
        for (const auto channel : stream->channels)
        {
            try { setTxEnabled(*stream, channel, false); }
            catch (...) { muteError = std::current_exception(); }
        }
    }
    // A stop that failed can still have stopped the stream, and the daemon then
    // refuses to stop it again. So a second failure counts as stopped. If it is
    // not, the daemon refuses to start it, and the next attempt stops it first.
    const bool repeated = stream->stopFailed.exchange(true);
    try
    {
        control_->stopStream(stream->session, stream->streamId);
        stream->stopFailed = false;
    }
    catch (const SessionLostError &) { return; }
    catch (const std::exception &error)
    {
        if (!repeated) throw;
        SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: repeating stop_stream failed: %s",
                       error.what());
    }
    stream->running = false;
    {
        std::lock_guard<std::mutex> lock(stream->mutex);
        stream->leftovers.end(steadyNs() + kBoardClockSettleNs);
    }
    {
        // Bursts still queued were discarded and will not play.
        std::lock_guard<std::mutex> lock(stream->statusMutex);
        stream->burstEnds.clear();
    }
    if (muteError) std::rethrow_exception(muteError);
}

void SoapyPlutoSky::parkTxStream(PlutoSkyStream *stream)
{
    std::lock_guard<std::mutex> park(stream->parkMutex);
    parkTxStreamLocked(stream);
}

void SoapyPlutoSky::parkTxStreamLocked(PlutoSkyStream *stream)
{
    // Called with parkMutex held. closeStream sets closing under parkMutex,
    // releases the lock and then joins the parking thread; this check is what
    // prevents a new parking thread from starting once closing is set.
    if (stream->closing) return;
    stream->active = false;
    stream->parked = true;
    ++stream->parkGeneration;
    if (!stream->parkThread.joinable())
        stream->parkThread = std::thread(&SoapyPlutoSky::runTxParking, this, stream);
    stream->parkCv.notify_all();
}

void SoapyPlutoSky::runTxParking(PlutoSkyStream *stream)
{
    std::unique_lock<std::mutex> park(stream->parkMutex);
    while (!stream->closing)
    {
        stream->parkCv.wait(park, [stream] { return stream->parked || stream->closing; });
        if (stream->closing) break;
        const uint64_t generation = stream->parkGeneration;
        const auto resumed = [stream, generation] {
            return !stream->parked || stream->closing || stream->parkGeneration != generation;
        };
        if (stream->parkCv.wait_for(park, kTxParkedStopDelay, resumed)) continue;
        // A burst written well ahead of its time may still be queued. Waiting
        // releases parkMutex, so the stream can be activated or closed
        // meanwhile. If the board's clock runs slower than the host's, the burst
        // ends a little later, which stopping the stream allows for.
        if (stream->parkCv.wait_until(park, queuedBurstsEnd(stream), resumed)) continue;
        try
        {
            stopParkedTxStream(stream, true);
        }
        catch (const std::exception &error)
        {
            SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: stopping parked TX stream failed: %s",
                           error.what());
        }
    }
}

// When the last sample sent leaves the board, or now if it already has. A time
// further ahead than a parked stream waits is cut to that.
std::chrono::steady_clock::time_point SoapyPlutoSky::queuedBurstsEnd(
    const PlutoSkyStream *stream) const
{
    const auto now = std::chrono::steady_clock::now();
    const SampleRates rates = ratesSnapshot();
    double boardTicks = 0.0;
    if (!estimateBoardTicks(rates, boardTicks)) return now;
    const double aheadTicks = static_cast<double>(stream->txNextFreeTick.load())
                            + static_cast<double>(rates.txDelayTicks) - boardTicks;
    if (aheadTicks <= 0.0) return now;
    const std::chrono::duration<double> ahead(aheadTicks / rates.tickRateHz);
    if (ahead >= kTxParkedMaxWait) return now + kTxParkedMaxWait;
    return now + std::chrono::duration_cast<std::chrono::steady_clock::duration>(ahead);
}

// The last tick a burst can end on and still play while stopping its stream waits
// for it.
double SoapyPlutoSky::drainLimitTicks() const
{
    const SampleRates rates = ratesSnapshot();
    double boardTicks = 0.0;
    if (!estimateBoardTicks(rates, boardTicks)) return std::numeric_limits<double>::infinity();
    return boardTicks
         + std::chrono::duration<double>(kTxEndBurstDrainTimeout).count() * rates.tickRateHz;
}

// Called with parkMutex held. Lets the last burst play out if asked to, then
// mutes TX and stops the daemon stream.
void SoapyPlutoSky::stopParkedTxStream(PlutoSkyStream *stream, const bool playQueued)
{
    if (!stream->parked) return;
    if (playQueued)
    {
        const double limitTicks = drainLimitTicks();
        std::unique_lock<std::mutex> lock(stream->statusMutex);
        const auto timeout = kTxEndBurstDrainTimeout + kTxEndBurstReportDelay;
        stream->statusCv.wait_for(lock, timeout, [stream, limitTicks] {
            return stream->discardBursts || stream->failed || stream->burstEnds.empty()
                || static_cast<double>(stream->burstEnds.front().endTicks) > limitTicks;
        });
    }
    stream->parked = false;
    stream->parkCv.notify_all();
    stopDaemonStream(stream);
    std::lock_guard<std::mutex> lock(stream->mutex);
    stream->accepting = false;
    stream->queue.clear();
}

// Ends every wait for a burst of this stream to play.
void SoapyPlutoSky::discardQueuedBursts(PlutoSkyStream *stream)
{
    {
        std::lock_guard<std::mutex> lock(stream->statusMutex);
        stream->discardBursts = true;
    }
    stream->statusCv.notify_all();
}

void SoapyPlutoSky::stopParkedTxStreams(const bool playQueued)
{
    std::vector<std::shared_ptr<PlutoSkyStream>> streams;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        streams = streams_;
    }
    for (const auto &stream : streams)
    {
        if (stream->direction != SOAPY_SDR_TX) continue;
        std::lock_guard<std::mutex> park(stream->parkMutex);
        stopParkedTxStream(stream.get(), playQueued);
    }
}

// Whether a stream runs that stopParkedTxStreams leaves running. One whose stop
// request failed may have stopped, so it does not count.
bool SoapyPlutoSky::unparkedStreamRuns()
{
    std::vector<std::shared_ptr<PlutoSkyStream>> streams;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        streams = streams_;
    }
    for (const auto &stream : streams)
    {
        std::lock_guard<std::mutex> park(stream->parkMutex);
        if (stream->running && !stream->parked && !stream->stopFailed) return true;
    }
    return false;
}

int SoapyPlutoSky::activateStream(SoapySDR::Stream *handle, const int flags,
                                  const long long timeNs, const size_t numElems)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (stream->direction == SOAPY_SDR_TX)
    {
        // A new time is for the next write, and the held elements have one of
        // their own. What a deactivated stream could not send is dropped. A write
        // still running on another thread takes the held elements with it.
        const bool timed = (flags & SOAPY_SDR_HAS_TIME) != 0;
        std::unique_lock<std::mutex> write(stream->txWriteMutex, std::try_to_lock);
        if (write.owns_lock())
        {
            if (stream->txWriterReset.load()) resetTxWriter(stream);
            if (timed && stream->active && stream->running && !stream->txStarvedStop.load())
                sendHeldBefore(handle, txBoardTicks(ratesSnapshot(), timeNs),
                               kTxDeactivateEndTimeoutUs);
            if (timed || !stream->active) stream->txCarryElems = 0;
        }
        if (!timed && startsOnWrite(stream, write.owns_lock())) return 0;
        return startStream(handle, flags, timeNs, numElems, write.owns_lock());
    }
    return startStream(handle, flags, timeNs, numElems, false);
}

// SoapyUHD activates the stream for the first send of a burst, also if that only ends
// a burst that has already ended. Leaves starting the board's stream, which turns the
// transmitter on, to the first write that has samples. ownsWriter: the caller holds
// txWriteMutex.
bool SoapyPlutoSky::startsOnWrite(PlutoSkyStream *stream, const bool ownsWriter)
{
    if (!uhdCompatibility_ || stream->sessionLost.load() || control_->sessionLost()) return false;
    std::lock_guard<std::mutex> park(stream->parkMutex);
    if (stream->running || stream->failed || stream->stopFailed) return false;
    if (ownsWriter) resetTxWriter(stream);
    else stream->txWriterReset.store(true);
    stream->txTicksValid = false;
    stream->txStarvedStop.store(true);
    stream->active = true;
    return true;
}

// Forgets the last run. Called with txWriteMutex held.
void SoapyPlutoSky::resetTxWriter(PlutoSkyStream *stream)
{
    stream->txWriterReset.store(false);
    stream->txBurstOpen = false;
    stream->txBurstAllLate = false;
    stream->txCarryElems = 0;
    stream->txPending.clear();
    stream->txPacer.reset();
    stream->txLateness.reset();
    stream->txLateSent = TxPacer::Time{};
    stream->txPackets = 0;
    stream->txDuplexPackets = 0;
    stream->txWindowWaits = 0;
    stream->txWindowWaitTotalUs = 0;
    stream->txWindowWaitMaxUs = 0;
    stream->txPaceWaits = 0;
    stream->txMaxSendGapUs = 0;
    stream->txMaxSteadySendGapUs = 0;
    stream->txMaxSteadyWindowWaitUs = 0;
    stream->txPastStartup = false;
    stream->txLastSent = TxPacer::Time{};
}

// ownsWriter: the caller holds txWriteMutex.
int SoapyPlutoSky::startStream(SoapySDR::Stream *handle, const int flags,
                               const long long timeNs, const size_t numElems,
                               const bool ownsWriter)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (!control_->sessionOpen(stream->session)) throw SessionLostError();
    std::lock_guard<std::mutex> starting(startMutex_);
    // SoapyUHD activates the stream for every burst, and a request for each makes
    // short ones late. The board refuses another rate while the stream runs.
    const bool ratesKnown = uhdCompatibility_ && stream->direction == SOAPY_SDR_TX
                         && stream->running && !stream->failed && !stream->stopFailed;
    if (!ratesKnown) refreshSampleRate();
    const SampleRates rates = ratesSnapshot();

    const bool timed = (flags & SOAPY_SDR_HAS_TIME) != 0;
    bool startTimed = false;
    uint64_t ticks = 0;
    if (timed)
    {
        ticks = stream->direction == SOAPY_SDR_RX
            ? rxBoardTicks(SoapySDR::timeNsToTicks(timeNs, rates.tickRateHz), rxOffsetTicks(rates))
            : txBoardTicks(rates, timeNs);
        // TX packet timestamps schedule RF playback. Starting its daemon pump
        // immediately lets the bounded slot window fill before that time.
        startTimed = stream->direction == SOAPY_SDR_RX;
    }

    if (stream->direction == SOAPY_SDR_RX)
    {
        // A new stream command replaces whatever the last one started.
        stopDaemonStream(stream);
        {
            std::lock_guard<std::mutex> lock(stream->mutex);
            if (uhdCompatibility_ && stream->burstLimited && !stream->replacedWarned)
            {
                // A USRP would queue it.
                stream->replacedWarned = true;
                SoapySDR::log(SOAPY_SDR_WARNING,
                              "plutosky: a stream command replaces the one before it, whose "
                              "samples have not all been read. Read them before the next command");
            }
            stream->endOfBurstDue = false;
            stream->queue.clear();
            stream->haveNextTicks = false;
            stream->queueOverflowed = false;
            stream->clockStepsExpected = 0;
            stream->rxTicksPerSample = rates.rxTicksPerSample;
            stream->accepting = false;
            stream->burstLimited = numElems > 0;
            stream->burstRemaining = numElems;
        }
        // Tells an error and packets of this run from late ones of the run
        // before, and another client may have set the clock since the last status
        // report.
        readBoardTime(stream, startTimed ? ticks : 0);
        {
            std::lock_guard<std::mutex> lock(stream->mutex);
            stream->accepting = true;
        }
        startDaemonStream(stream, startTimed, ticks);
        if (!stream->active) activeRxStreams_.fetch_add(1, std::memory_order_release);
    }
    else
    {
        std::lock_guard<std::mutex> park(stream->parkMutex);
        if (stream->parked)
        {
            stream->parked = false;
            stream->parkCv.notify_all();
        }
        stream->txTicks = ticks;
        stream->txTicksValid = timed;
        stream->txBurstTimed = timed;
        stream->txStaleTicks.store(0);
        stream->txTimesForgotten.store(false);
        stream->txLastWriteMs.store(0);
        if (stream->stopFailed || stream->failed) stopDaemonStream(stream);
        if (!stream->running)
        {
            // Stopping the daemon stream ended whatever burst was open and
            // discarded what was queued. A write may still have been running
            // then, so its state is reset here and not when the stream stops.
            stream->txNextFreeTick.store(0);
            stream->txFirstTick.store(0);
            if (ownsWriter) resetTxWriter(stream);
            else stream->txWriterReset.store(true);
            stream->consumedTicks.store(0);
            stream->txPlayedTicks.store(0);
            stream->txStaleConsumed.store(0);
            // While this device had no stream running, the clock or its rate
            // may have been changed by this or another client, or the board
            // may have restarted.
            readBoardTime();
            startDaemonStream(stream, startTimed, ticks);
            try
            {
                for (const auto channel : stream->channels) setTxEnabled(*stream, channel, true);
            }
            catch (...)
            {
                stopDaemonStream(stream);
                throw;
            }
        }
        // Only now, so that a write after a failed restart tries it again.
        stream->txStarvedStop.store(false);
    }

    stream->active = true;
    return 0;
}

// Ends the open burst if samples of it are still queued ahead of the air, so
// that they play. SoapyUHD needs this: it does not write the empty end-of-burst
// send of a UHD application, and only deactivates the stream. Returns whether the
// burst was over before that, so that nothing is left to end.
bool SoapyPlutoSky::endQueuedBurst(PlutoSkyStream *stream)
{
    // A write still running on another thread means the application is
    // aborting, not ending a burst it has finished writing.
    std::unique_lock<std::mutex> write(stream->txWriteMutex, std::try_to_lock);
    if (!write.owns_lock()) return false;
    if (stream->txWriterReset.load()) resetTxWriter(stream);
    // Held elements can be all of the burst. They have no time yet if the burst
    // has none, and one that means nothing any more if the clock was changed
    // after it had passed, or went back a long way.
    const bool held = stream->txCarryElems != 0
                   && (!stream->txTicksValid
                       || (stream->txTicks > stream->txStaleTicks.load()
                           && !stream->txTimesForgotten.load()));
    if (!stream->txBurstOpen && !held) return false;
    // The board reports a burst that came too late as a whole, so it gets the end
    // as well, and the samples if all of them are still held. The stream runs on, and
    // the next burst can still be in time.
    const bool allLate =
        uhdCompatibility_ && (stream->txBurstOpen ? stream->txBurstAllLate : held);
    double boardTicks = 0.0;
    uint64_t queuedUntil = stream->txNextFreeTick.load();
    if (held && stream->txTicksValid) queuedUntil = std::max(queuedUntil, stream->txTicks);
    if (!allLate && (!held || stream->txTicksValid)
        && estimateBoardTicks(ratesSnapshot(), boardTicks)
        && static_cast<double>(queuedUntil) <= boardTicks)
        return true;
    const int ret = writeStreamLocked(reinterpret_cast<SoapySDR::Stream *>(stream), nullptr, 0,
                                      SOAPY_SDR_END_BURST, 0, kTxDeactivateEndTimeoutUs);
    if (uhdCompatibility_ && ret == SOAPY_SDR_TIMEOUT)
        SoapySDR::log(SOAPY_SDR_WARNING,
                      "plutosky: the transmit queue is full of samples for later and has no room "
                      "for the end of the burst, so they are dropped. End such a burst with its "
                      "last samples");
    return false;
}

// Tells a UHD program that waits for it that a burst has ended which it ended too
// late for the board to do so.
void SoapyPlutoSky::pushBurstAck(PlutoSkyStream *stream, const uint64_t endTicks)
{
    const SampleRates rates = ratesSnapshot();
    pushStatus(stream, 0, SOAPY_SDR_HAS_TIME | SOAPY_SDR_END_BURST,
               ticksToNs(static_cast<long long>(endTicks + rates.txDelayTicks), rates.tickRateHz));
}

int SoapyPlutoSky::deactivateStream(SoapySDR::Stream *handle, const int, const long long)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    bool over = false;
    uint64_t endTicks = 0;
    int ret = 0;
    try
    {
        if (stream->direction == SOAPY_SDR_TX)
        {
            // The module has stopped a starved stream, which ended its burst.
            if (stream->txStarvedStop.load()) over = stream->txBurstOpen;
            else if (stream->running) over = endQueuedBurst(stream);
        }
        endTicks = stream->txNextFreeTick.load();
        parkOrStopStream(stream);
    }
    catch (const std::exception &error)
    {
        SoapySDR::logf(SOAPY_SDR_ERROR, "plutosky: deactivating stream %lld failed: %s",
                       static_cast<long long>(stream->streamId), error.what());
        ret = SOAPY_SDR_STREAM_ERROR;
    }
    // The burst has played, also if the board did not stop the stream.
    if (uhdCompatibility_ && over && !stream->failed)
    {
        stream->txBurstOpen = false;
        pushBurstAck(stream, endTicks);
    }
    return ret;
}

// Parks a transmit stream whose burst has ended and stops any other stream. The
// stream is deactivated even if the board does not stop it, which throws.
void SoapyPlutoSky::parkOrStopStream(PlutoSkyStream *stream)
{
    stream->txStarvedStop.store(false);
    if (stream->direction == SOAPY_SDR_TX && stream->running && !stream->txBurstOpen
        && !stream->failed)
    {
        parkTxStream(stream);
        return;
    }
    if (stream->direction == SOAPY_SDR_TX && stream->running)
    {
        const double limitTicks = drainLimitTicks();
        std::unique_lock<std::mutex> lock(stream->statusMutex);
        if (!stream->burstEnds.empty()
            && static_cast<double>(stream->burstEnds.front().endTicks) <= limitTicks)
        {
            const uint64_t endTick = stream->burstEnds.front().endTicks;
            const auto timeout = kTxEndBurstDrainTimeout + kTxEndBurstReportDelay;
            stream->statusCv.wait_for(lock, timeout, [stream, endTick] {
                return stream->discardBursts || stream->failed || stream->burstEnds.empty()
                    || stream->burstEnds.front().endTicks != endTick;
            });
        }
    }
    const bool rxWasActive = stream->active && stream->direction == SOAPY_SDR_RX;
    const bool rxRan = rxWasActive && stream->running;
    std::exception_ptr stopError;
    {
        // The parking thread may be stopping a starved stream at this moment.
        std::lock_guard<std::mutex> park(stream->parkMutex);
        stream->parked = false;
        try { stopDaemonStream(stream); }
        catch (...) { stopError = std::current_exception(); }
    }
    stream->parkCv.notify_all();
    stream->active = false;
    if (rxWasActive) activeRxStreams_.fetch_sub(1, std::memory_order_release);
    {
        std::lock_guard<std::mutex> lock(stream->mutex);
        stream->accepting = false;
        if (uhdCompatibility_ && rxRan)
        {
            // A UHD program can read what arrived before it stopped the stream, and
            // the last of it ends the burst.
            if (stream->queue.empty()) stream->endOfBurstDue = true;
            else stream->queue.back().endOfBurst = true;
        }
        else if (!uhdCompatibility_ || stream->direction == SOAPY_SDR_TX) stream->queue.clear();
    }
    stream->cv.notify_all();
    if (stopError) std::rethrow_exception(stopError);
}

int SoapyPlutoSky::readStream(SoapySDR::Stream *handle, void *const *buffs, const size_t numElems,
                              int &flags, long long &timeNs, const long timeoutUs)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (stream->direction != SOAPY_SDR_RX) return SOAPY_SDR_NOT_SUPPORTED;
    if (stream->sessionLost.load() || control_->sessionLost()) return SOAPY_SDR_STREAM_ERROR;
    const SampleRates rates = ratesSnapshot();

    std::unique_lock<std::mutex> lock(stream->mutex);
    if (stream->queue.empty())
    {
        const auto deadline = std::chrono::steady_clock::now() + callerTimeout(timeoutUs);
        while (stream->queue.empty() && !stream->sessionLost.load())
        {
            if (stream->endOfBurstDue)
            {
                stream->endOfBurstDue = false;
                stream->burstLimited = false;
                flags = SOAPY_SDR_END_BURST;
                return 0;
            }
            // Everything received before the board stopped the stream is read.
            if (stream->failed.load()) return SOAPY_SDR_STREAM_ERROR;
            const auto now = std::chrono::steady_clock::now();
            if (now >= deadline) return SOAPY_SDR_TIMEOUT;
            const auto waitUntil = std::min(deadline, now + std::chrono::seconds(1));
            stream->cv.wait_until(lock, waitUntil);
            lock.unlock();
            lock.lock();
        }
        if (stream->sessionLost.load()) return SOAPY_SDR_STREAM_ERROR;
    }

    RxPacket &packet = stream->queue.front();
    if (packet.afterLoss)
    {
        // Reported where the samples are missing, and only once.
        packet.afterLoss = false;
        return SOAPY_SDR_OVERFLOW;
    }
    const size_t channels = stream->channels.size();
    const size_t totalElems = packet.samples / channels;
    const size_t remaining = totalElems - packet.consumedElems;
    size_t take = remaining < numElems ? remaining : numElems;
    if (stream->burstLimited && take > stream->burstRemaining) take = stream->burstRemaining;

    payloadToHost(stream->wire, stream->host, packet.payload.data(),
                  packet.consumedElems * channels, take, channels, buffs, 0,
                  stream->staging.data());

    flags = SOAPY_SDR_HAS_TIME;
    timeNs = ticksToNs(
        rxClientTicks(packet.ticks + packet.consumedElems * rates.rxTicksPerSample,
                      rxOffsetTicks(rates)),
        rates.tickRateHz);
    packet.consumedElems += take;

    bool burstDone = false;
    if (stream->burstLimited)
    {
        stream->burstRemaining -= take;
        burstDone = stream->burstRemaining == 0;
    }

    if (burstDone)
    {
        flags |= SOAPY_SDR_END_BURST;
        stream->burstLimited = false;
        stream->accepting = false;
        stream->queue.clear();
    }
    else if (packet.consumedElems < totalElems)
    {
        flags |= SOAPY_SDR_MORE_FRAGMENTS;
    }
    else
    {
        if (packet.endOfBurst)
        {
            flags |= SOAPY_SDR_END_BURST;
            if (uhdCompatibility_) stream->burstLimited = false;
        }
        stream->queue.pop_front();
    }
    lock.unlock();

    if (burstDone)
    {
        try
        {
            stopDaemonStream(stream);
        }
        catch (const std::exception &error)
        {
            SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: stop_stream failed: %s", error.what());
        }
    }

    return static_cast<int>(take);
}

// macOS coalesces timers for ordinary sleeps. mach_wait_until waits on an
// absolute deadline without that slack.
static void sleepUntil(TxPacer::Time deadline)
{
#ifdef __APPLE__
    static const mach_timebase_info_data_t timebase = [] {
        mach_timebase_info_data_t info;
        mach_timebase_info(&info);
        return info;
    }();
    const auto now = TxPacer::Clock::now();
    if (deadline <= now) return;
    const auto ns = static_cast<uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(deadline - now).count());
    mach_wait_until(mach_absolute_time() + ns * timebase.denom / timebase.numer);
#else
    std::this_thread::sleep_until(deadline);
#endif
}

int SoapyPlutoSky::writeStream(SoapySDR::Stream *handle, const void *const *buffs,
                               const size_t numElems, int &flags, const long long timeNs,
                               const long timeoutUs)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (stream->direction != SOAPY_SDR_TX) return SOAPY_SDR_NOT_SUPPORTED;
    std::lock_guard<std::mutex> write(stream->txWriteMutex);
    if (stream->txWriterReset.load()) resetTxWriter(stream);
    return writeStreamLocked(handle, buffs, numElems, flags, timeNs, timeoutUs);
}

// Where a burst without a time starts. The board plays its queue in order, so a
// packet stamped before the end of what is queued would be dropped as late.
uint64_t SoapyPlutoSky::untimedStartTicks(const PlutoSkyStream *stream, const SampleRates &rates)
{
    const auto now = static_cast<long long>(control_->hardwareTime());
    return std::max(static_cast<uint64_t>(
                        now + SoapySDR::timeNsToTicks(kTxUntimedLeadNs, rates.tickRateHz)),
                    stream->txNextFreeTick.load());
}

// Reports a gap in the open burst, which the board does not always do.
void SoapyPlutoSky::pushGap(PlutoSkyStream *stream, const SampleRates &rates,
                            const uint64_t fromTicks, const uint64_t toTicks)
{
    if (uhdCompatibility_)
    {
        std::lock_guard<std::mutex> lock(stream->statusMutex);
        const bool known = stream->underflowTicks >= fromTicks;
        stream->gapEndTicks = toTicks;
        if (known) return;
    }
    pushStatus(stream, SOAPY_SDR_UNDERFLOW, SOAPY_SDR_HAS_TIME,
               ticksToNs(static_cast<long long>(fromTicks), rates.tickRateHz));
}

// Deals with a packet that is too late, or about to be: the program paused, or the
// host was busy. The board would drop it, and all that follow it as long as the
// program is no faster than the sample rate. goesOn: the write has no time of its own
// and is a UHD program's, whose burst a USRP goes on with at once. Returns whether to
// skip the packet.
bool SoapyPlutoSky::skipLatePacket(PlutoSkyStream *stream, const SampleRates &rates,
                                   const double boardTicks, const double shortLeadTicks,
                                   const bool startsWrite, const bool goesOn,
                                   const bool endOfBurst)
{
    // The estimate of the board's clock is off by the network's delay, so a lead
    // that looks sufficient can fall short. The board's reports tell.
    const double leadTicks = static_cast<double>(stream->txTicks) - boardTicks;
    const bool shortLead = leadTicks < shortLeadTicks;
    const auto now = TxPacer::Clock::now();
    const int64_t nowMs = steadyMs();
    const int64_t reportMs = stream->txLateReportMs.load();
    const bool reported =
        reportMs > stream->txMovedMs + kTxLateReportMs && nowMs - reportMs < kTxLateReportMs;
    const bool moves = !stream->txBurstTimed ? shortLead || reported
        : goesOn ? leadTicks < 0.0 || reported
        : startsWrite && stream->txLateness.lasts(now, shortLead, reported,
                                                  stream->txLateCount.load(), stream->txPackets);
    if (moves)
    {
        // The burst goes on a little ahead of the clock. The board plays zeros
        // until then, but it does not report every such gap.
        const uint64_t queuedUntil = stream->txNextFreeTick.load();
        // Packets that the board has reported show that the short lead is not enough.
        const long long leadNs = stream->txBurstTimed && goesOn && !reported
            ? kTxGoOnLeadNs : kTxUntimedLeadNs;
        const uint64_t ticks = std::max(
            static_cast<uint64_t>(boardTicks + SoapySDR::timeNsToTicks(leadNs, rates.tickRateHz)),
            queuedUntil);
        // For a report alone, a gap has to win some lead.
        const uint64_t least = shortLead ? 0 : static_cast<uint64_t>(shortLeadTicks);
        if (ticks <= stream->txTicks + least) return false;
        if (stream->txBurstOpen) pushGap(stream, rates, queuedUntil, ticks);
        stream->txTicks = ticks;
        stream->txBurstTimed = false;
        stream->txMovedMs = nowMs;
        return false;
    }
    // Skipping late packets lets the program catch up as fast as it writes. The
    // board still gets one now and then, to report them, and the end of the burst.
    if (leadTicks >= 0.0) return false;
    if (!endOfBurst && now - stream->txLateSent < kTxLateReportInterval) return true;
    stream->txLateSent = now;
    return false;
}

// Sends the held elements in a packet of their own ahead of a write that does
// not follow them, padded with zeros, which the board would play in the gap
// anyway. They are dropped if the write starts before the padding ends, or if
// their own time is too close to reach the board. Returns an error if they could
// not be sent, and then they are still held.
int SoapyPlutoSky::sendHeldBefore(SoapySDR::Stream *handle, const uint64_t ticks,
                                  const long timeoutUs)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (stream->txCarryElems == 0) return 0;
    const SampleRates rates = ratesSnapshot();
    const bool untimed = !stream->txTicksValid;
    if (untimed)
    {
        stream->txTicks = untimedStartTicks(stream, rates);
        stream->txTicksValid = true;
        stream->txBurstTimed = false;
        stream->txMovedMs = steadyMs();
    }
    const size_t paddedElems =
        paddedPacketElems(stream->wire, stream->channels.size(), stream->txCarryElems);
    double boardTicks = 0.0;
    const bool late = (!untimed && stream->txTicks <= stream->txStaleTicks.load())
                   || (estimateBoardTicks(rates, boardTicks)
                       && static_cast<double>(stream->txTicks)
                              < boardTicks + kTxPacketLeadSeconds * rates.tickRateHz);
    if (late || ticks < stream->txTicks + paddedElems * rates.txTicksPerSample)
    {
        SoapySDR::logf(SOAPY_SDR_DEBUG, "plutosky: TX stream %lld drops %zu held samples: %s",
                       static_cast<long long>(stream->streamId), stream->txCarryElems,
                       late ? "their time has passed" : "the next write starts too soon");
        stream->txCarryElems = 0;
        return 0;
    }
    const int ret = writeStreamLocked(handle, nullptr, 0, 0, 0, timeoutUs, true);
    if (ret < 0 && untimed) stream->txTicksValid = false;
    return ret;
}

int SoapyPlutoSky::writeStreamLocked(SoapySDR::Stream *handle, const void *const *buffs,
                                     const size_t numElems, const int flags,
                                     const long long timeNs, const long timeoutUs,
                                     const bool flushHeld)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    if (stream->sessionLost.load() || control_->sessionLost() || stream->failed.load())
        return SOAPY_SDR_STREAM_ERROR;
#ifdef __linux__
    // Linux pads every sleep with 50 us of timer slack unless the thread asks
    // for less, and the spin would have to cover it.
    static thread_local bool timerSlackSet = false;
    if (!timerSlackSet)
    {
        ::prctl(PR_SET_TIMERSLACK, kTxTimerSlackNs, 0, 0, 0);
        timerSlackSet = true;
    }
#endif
    // A write of no samples that ends a burst sends an empty end-of-burst
    // packet, or the elements held from the write before. Any other write of no
    // samples has nothing to send, unless it is asked to send those elements.
    const bool ends = (flags & SOAPY_SDR_END_BURST) != 0 && stream->running;
    bool emptyEndOfBurst = numElems == 0 && ends && stream->txBurstOpen;
    const bool flushesHeld = (ends || flushHeld) && stream->txCarryElems != 0
                          && !stream->txStarvedStop.load();
    if (numElems == 0 && !emptyEndOfBurst && !flushesHeld) return 0;
    if (stream->txStarvedStop.load())
    {
        if (emptyEndOfBurst)
        {
            // The starved stream is stopped or about to be, which ends the
            // burst. Restarting it only to end that burst would key the
            // transmitter for nothing.
            stream->txBurstOpen = false;
            stream->txTicksValid = false;
            stream->txCarryElems = 0;
            if (uhdCompatibility_) pushBurstAck(stream, stream->txNextFreeTick.load());
            return 0;
        }
        // What is held belongs to the burst that starved.
        stream->txCarryElems = 0;
        startStream(handle, 0, 0, 0, true);
    }
    stream->txLastWriteMs.store(steadyMs());
    // An open burst that had played when the clock was changed, or that the new
    // time has passed, goes on by the new clock. Stamped by the old one, it could
    // hold up everything after it, or all the rest of it would be late.
    const uint64_t staleTicks = stream->txStaleTicks.exchange(0);
    const bool forgotten = stream->txTimesForgotten.exchange(false);
    const bool passed = staleTicks != 0 && stream->txTicks <= staleTicks
                     && (stream->txBurstOpen || stream->txCarryElems != 0);
    // Nothing of a burst that is all held is in the queue yet.
    const bool allHeld = !stream->txBurstOpen && stream->txCarryElems != 0;
    if (stream->txTicksValid && (passed || (forgotten && allHeld)))
    {
        stream->txTicksValid = false;
        // Held elements go on by the new clock in front of a write without a
        // time. In front of one with a time they have none.
        if (numElems != 0 && (flags & SOAPY_SDR_HAS_TIME) != 0) stream->txCarryElems = 0;
    }

    const size_t channels = stream->channels.size();
    const SampleRates rates = ratesSnapshot();
    const double txRate = rates.txHz;
    size_t carried = stream->txCarryElems;
    std::chrono::steady_clock::duration heldTime{};
    if (numElems == 0)
    {
        // The burst ends on the tick after its last sample whatever time the
        // write carries. The board counts an earlier end as late, and plays a
        // later one as a gap in the burst.
        if ((flags & SOAPY_SDR_HAS_TIME) != 0 && stream->txTicksValid)
        {
            const uint64_t ticks = txBoardTicks(rates, timeNs);
            const uint64_t endTicks = stream->txTicks + carried * rates.txTicksPerSample;
            if (ticks != endTicks)
                SoapySDR::logf(SOAPY_SDR_DEBUG,
                               "plutosky: TX stream %lld ends its burst at tick %llu, not at the "
                               "requested tick %llu",
                               static_cast<long long>(stream->streamId),
                               static_cast<unsigned long long>(endTicks),
                               static_cast<unsigned long long>(ticks));
        }
    }
    else if ((flags & SOAPY_SDR_HAS_TIME) != 0)
    {
        const uint64_t ticks = txBoardTicks(rates, timeNs);
        const uint64_t carriedTicks = carried * rates.txTicksPerSample;
        // Held elements only belong in front of this write when it starts on
        // the sample after them.
        if (carried != 0
            && (!stream->txTicksValid || ticks != stream->txTicks + carriedTicks))
        {
            const auto heldStarted = std::chrono::steady_clock::now();
            const int held = sendHeldBefore(handle, ticks, timeoutUs);
            if (held < 0) return held;
            heldTime = std::chrono::steady_clock::now() - heldStarted;
            carried = 0;
        }
        stream->txTicks = ticks - (carried != 0 ? carriedTicks : 0);
        stream->txTicksValid = true;
        stream->txBurstTimed = true;
        stream->txLateness.reset();
        // Late packets reported from now on can be those of the burst before.
        if (uhdCompatibility_) stream->txMovedMs = steadyMs();
    }
    stream->txCarryElems = 0;

    const void *const *src = buffs;
    const size_t total = numElems + carried;
    // Held elements go out as the burst's last packet and end it there.
    if (total != 0) emptyEndOfBurst = false;
    if (carried != 0)
    {
        const size_t elemBytes = hostElementBytes(stream->host);
        stream->txJoined.resize(channels);
        stream->txJoinedPtrs.resize(channels);
        for (size_t ch = 0; ch < channels; ch++)
        {
            std::vector<uint8_t> &joined = stream->txJoined[ch];
            joined.resize(total * elemBytes);
            std::memcpy(joined.data(), stream->txCarry[ch].data(), carried * elemBytes);
            if (numElems != 0)
                std::memcpy(joined.data() + carried * elemBytes, buffs[ch], numElems * elemBytes);
            stream->txJoinedPtrs[ch] = joined.data();
        }
        src = stream->txJoinedPtrs.data();
    }
    const bool untimed = !stream->txTicksValid;
    // Elements of this call written so far, given the joined count sent.
    const auto writeResult = [stream, carried, untimed](size_t done, int error) {
        if (done == 0)
        {
            stream->txCarryElems = carried;
            // The time worked out below is only good for this call.
            if (untimed) stream->txTicksValid = false;
            return error;
        }
        return static_cast<int>(done - carried);
    };
    if (untimed)
    {
        stream->txTicks = untimedStartTicks(stream, rates);
        stream->txTicksValid = true;
        stream->txBurstTimed = false;
        stream->txMovedMs = steadyMs();
    }

    const auto deadline = std::chrono::steady_clock::now() + callerTimeout(timeoutUs) - heldTime;
    size_t sent = 0;
    const auto writeStarted = TxPacer::Clock::now();
    auto previousSend = writeStarted;
    long long maxSendGapUs = 0;
    while (sent < total || emptyEndOfBurst)
    {
        if (stream->sessionLost.load() || control_->sessionLost())
            return writeResult(sent, SOAPY_SDR_STREAM_ERROR);
        const size_t remaining = total - sent;
        size_t take = exactPacketElems(stream->wire, channels, remaining, stream->elemsPerPacket);
        size_t pad = 0;
        const bool pads = flushHeld || (flags & SOAPY_SDR_END_BURST) != 0;
        // The last block of a burst needs no packet of its own.
        if (pads && stream->wire == WireFormat::Bfp8 && remaining <= stream->elemsPerPacket)
            take = remaining;
        if (take == 0 && !emptyEndOfBurst)
        {
            // What is left of the write is less than the board can tell from its
            // padding: one cs8 element of one channel, or part of a bfp8 block.
            take = remaining;
            if (!pads)
            {
                const size_t elemBytes = hostElementBytes(stream->host);
                stream->txCarry.resize(channels);
                for (size_t ch = 0; ch < channels; ch++)
                {
                    const uint8_t *from = static_cast<const uint8_t *>(src[ch]) + sent * elemBytes;
                    stream->txCarry[ch].assign(from, from + take * elemBytes);
                }
                stream->txCarryElems = take;
                sent += take;
                break;
            }
        }
        pad = paddedPacketElems(stream->wire, channels, take) * channels - take * channels;
        const bool last = sent + take == total;
        const bool endOfBurst = last && (flags & SOAPY_SDR_END_BURST) != 0;

        // The daemon's consumed counter is the only backpressure the module has.
        // Deactivating the stream on another thread ends the wait.
        bool waitedForWindow = false;
        const auto windowWaitStarted = TxPacer::Clock::now();
        while (true)
        {
            if (stream->sessionLost.load() || control_->sessionLost()
                || stream->failed.load())
                return writeResult(sent, SOAPY_SDR_STREAM_ERROR);
            // A packet whose end the board's clock has passed was played or
            // dropped as late. Status can arrive late over TCP, so the
            // estimated board time frees the window too.
            double boardTicks = 0.0;
            uint64_t consumed = stream->consumedTicks.load();
            // It may still count packets from before the clock went back.
            if (consumed <= stream->txStaleConsumed.load()) consumed = 0;
            consumed = std::max(consumed, stream->txPlayedTicks.exchange(0));
            if (estimateBoardTicks(rates, boardTicks))
                consumed = std::max(consumed, static_cast<uint64_t>(boardTicks));
            while (!stream->txPending.empty() && stream->txPending.front() <= consumed)
            {
                stream->txPending.pop_front();
            }
            if (stream->txPending.size() < stream->window) break;
            if (!waitedForWindow)
            {
                stream->txWindowWaits++;
                waitedForWindow = true;
            }
            if (!stream->running || std::chrono::steady_clock::now() >= deadline)
            {
                return writeResult(sent, SOAPY_SDR_TIMEOUT);
            }
            std::this_thread::sleep_for(kTxWindowPollInterval);
        }
        if (waitedForWindow)
        {
            const auto waitedUs = static_cast<long long>(std::chrono::duration_cast<
                std::chrono::microseconds>(TxPacer::Clock::now() - windowWaitStarted).count());
            stream->txWindowWaitTotalUs += waitedUs;
            stream->txWindowWaitMaxUs = std::max(stream->txWindowWaitMaxUs, waitedUs);
            if (stream->txPastStartup)
                stream->txMaxSteadyWindowWaitUs = std::max(stream->txMaxSteadyWindowWaitUs, waitedUs);
            if (waitedUs >= kTxWindowWaitLogUs)
                SoapySDR::logf(SOAPY_SDR_DEBUG,
                               "plutosky: TX window blocked %lld us consumed=%llu pending=%zu",
                               waitedUs, static_cast<unsigned long long>(stream->consumedTicks.load()),
                               stream->txPending.size());
        }

        // Held elements that end a burst, or go out ahead of a gap, belong where
        // they are, and so does an empty end of burst.
        double boardTicks = 0.0;
        const bool clockKnown = estimateBoardTicks(rates, boardTicks);
        // A small window does not hold much lead.
        const double halfWindowTicks = 0.5 * static_cast<double>(
            stream->window * stream->elemsPerPacket * rates.txTicksPerSample);
        const double shortLeadTicks =
            std::min(kTxPacketLeadSeconds * rates.tickRateHz, halfWindowTicks);
        const bool goesOn = uhdCompatibility_ && (flags & SOAPY_SDR_HAS_TIME) == 0;
        const bool skipped = clockKnown && numElems != 0 && !flushHeld
            && skipLatePacket(stream, rates, boardTicks, shortLeadTicks, sent == 0, goesOn,
                              endOfBurst);
        // The estimate is behind the board's clock, never ahead of it.
        const bool late = clockKnown && static_cast<double>(stream->txTicks) < boardTicks;
        stream->txBurstAllLate = late && (!stream->txBurstOpen || stream->txBurstAllLate);
        if (skipped)
        {
            stream->txTicks += take * rates.txTicksPerSample;
            stream->txBurstOpen = true;
            sent += take;
            continue;
        }

        const size_t payloadBytes = payloadBytesFor(stream->wire, take * channels + pad);
        uint8_t *datagram = stream->packet.data();
        writePacketHeader(datagram, static_cast<uint32_t>(stream->streamId),
                          packetClassOf(stream->wire), stream->txCount, stream->txTicks,
                          payloadBytes, endOfBurst);
        hostToPayload(stream->wire, stream->host, src, sent, take, channels,
                      datagram + kVitaHeaderBytes, pad, stream->staging.data());
        const size_t total = packetBytes(payloadBytes, endOfBurst);
        if (endOfBurst) writeTrailer(datagram + total - kWordBytes, true);

        const bool duplex = activeRxStreams_.load(std::memory_order_acquire) != 0;
        const double neededSps = clockKnown
            ? TxPacer::neededRate(txRate, static_cast<double>(stream->txTicks) - boardTicks,
                                  shortLeadTicks, halfWindowTicks)
            : txRate;
        const double rateLimitSps =
            duplex ? TxPacer::duplexRateLimit(stream->duplexTxRateLimitSps, neededSps)
                   : TxPacer::rateLimit(stream->txOnlyRateLimitSps, neededSps);
        const auto pacingNow = TxPacer::Clock::now();
        const auto sendAt = stream->txPacer.readyAt(pacingNow);
        if (sendAt > pacingNow)
        {
            stream->txPaceWaits++;
            if (sendAt >= deadline)
                return writeResult(sent, SOAPY_SDR_TIMEOUT);
            auto tail = std::chrono::nanoseconds(stream->txSpinTailNs.load());
            const auto sleepEnd = sendAt - tail;
            if (sleepEnd > TxPacer::Clock::now())
            {
                sleepUntil(sleepEnd);
                const auto wanted = std::chrono::duration_cast<std::chrono::nanoseconds>(
                    TxPacer::Clock::now() - sleepEnd) + kTxSpinTailMargin;
                // A late wake sends its packet late, so a longer overshoot
                // takes effect at once and the tail eases down afterwards.
                if (wanted > tail) tail = wanted;
                else tail += (wanted - tail) / kTxSpinTailGain;
            }
            else
            {
                tail -= tail / kTxSpinTailDecay;
            }
            tail = std::max<std::chrono::nanoseconds>(
                kTxSpinTailMin, std::min<std::chrono::nanoseconds>(tail, kTxSpinTailMax));
            stream->txSpinTailNs.store(tail.count());
            while (TxPacer::Clock::now() < sendAt)
                std::atomic_signal_fence(std::memory_order_seq_cst);
        }

        if (stream->sessionLost.load() || control_->sessionLost())
            return writeResult(sent, SOAPY_SDR_STREAM_ERROR);
        recordSendMargin(stream, rates);
        const auto sendStarted = TxPacer::Clock::now();
        // A full interface send queue is transient. macOS reports it as
        // ENOBUFS on a UDP socket instead of blocking.
        const auto sendDeadline = sendStarted + kTxSendRetryLimit;
        while (::send(stream->txSocket, datagram, total, 0) < 0)
        {
            const int error = errno;
            const bool transient = error == ENOBUFS || error == EAGAIN || error == EWOULDBLOCK
                                || error == EINTR;
            if (!transient || TxPacer::Clock::now() >= sendDeadline)
            {
                SoapySDR::logf(SOAPY_SDR_ERROR, "plutosky: TX stream %lld send failed: %s",
                               static_cast<long long>(stream->streamId), std::strerror(error));
                return writeResult(sent, SOAPY_SDR_STREAM_ERROR);
            }
            if (!stream->txSendQueueWarned)
            {
                stream->txSendQueueWarned = true;
                SoapySDR::logf(SOAPY_SDR_WARNING,
                               "plutosky: TX stream %lld send queue full (%s), retrying",
                               static_cast<long long>(stream->streamId), std::strerror(error));
            }
            std::this_thread::sleep_for(kTxSendRetryWait);
        }

        const auto sentAt = TxPacer::Clock::now();
        maxSendGapUs = std::max(maxSendGapUs, static_cast<long long>(
            std::chrono::duration_cast<std::chrono::microseconds>(sentAt - previousSend).count()));
        previousSend = sentAt;
        if (stream->txPackets != 0)
        {
            const auto gapUs = static_cast<long long>(
                std::chrono::duration_cast<std::chrono::microseconds>(sentAt - stream->txLastSent)
                    .count());
            stream->txMaxSendGapUs = std::max(stream->txMaxSendGapUs, gapUs);
            if (stream->txPastStartup)
                stream->txMaxSteadySendGapUs = std::max(stream->txMaxSteadySendGapUs, gapUs);
        }
        else stream->txFirstTick.store(stream->txTicks);
        stream->txLastSent = sentAt;
        stream->txPackets++;
        if (duplex) stream->txDuplexPackets++;

        stream->txCount = (stream->txCount + 1) % kPacketCountModulus;
        const uint64_t packetElems = (take * channels + pad) / channels;
        stream->txPacer.sent(sendStarted, packetElems, rateLimitSps);
        // The daemon reports a packet as its timestamp plus the samples of all its
        // channels, which is its end tick only when there is one channel and a
        // sample spans one tick.
        const uint64_t consumedAfter = stream->txTicks + packetElems * channels;
        stream->txTicks += packetElems * rates.txTicksPerSample;
        if (stream->txTicks - stream->txFirstTick.load() >=
            static_cast<uint64_t>(rates.tickRateHz * kTxStartupDiagnosticSeconds))
            stream->txPastStartup = true;
        stream->txPending.push_back(consumedAfter);
        // An empty packet still takes the sample period it is stamped with.
        // One stamped in front of the queue is dropped and does not shorten it.
        stream->txNextFreeTick.store(std::max(
            stream->txNextFreeTick.load(),
            stream->txTicks + (packetElems == 0 ? rates.txTicksPerSample : 0)));
        stream->txBurstOpen = !endOfBurst;
        if (endOfBurst)
        {
            stream->txLateness.reset();
            // A burst that was too late as a whole when it was sent gets no
            // acknowledgement, only the time errors. But a program that ends it with
            // a send of its own waits for one.
            if (!uhdCompatibility_ || !stream->txBurstAllLate || numElems == 0)
            {
                std::lock_guard<std::mutex> lock(stream->statusMutex);
                stream->burstEnds.push_back(TxBurstEnd{consumedAfter, stream->txTicks});
            }
        }
        sent += take;
        emptyEndOfBurst = false;
    }

    // An untimed write after an end of burst starts a new burst with a time of
    // its own. Held elements that are all of a burst so far keep the time the
    // application gave them.
    if (!stream->txBurstOpen && (stream->txCarryElems == 0 || untimed))
        stream->txTicksValid = false;

    if ((flags & SOAPY_SDR_END_BURST) != 0)
        SoapySDR::logf(SOAPY_SDR_DEBUG,
                      "plutosky: TX burst samples=%zu write_us=%lld max_send_gap_us=%lld "
                      "packets=%zu window_waits=%zu window_wait_total_us=%lld "
                      "window_wait_max_us=%lld steady_window_wait_max_us=%lld "
                      "pace_waits=%zu max_packet_gap_us=%lld steady_packet_gap_max_us=%lld "
                      "duplex_packets=%zu duplex_rate_limit_sps=%.0f tx_only_rate_limit_sps=%.0f",
                      sent, static_cast<long long>(std::chrono::duration_cast<std::chrono::microseconds>(
                          TxPacer::Clock::now() - writeStarted).count()), maxSendGapUs,
                      stream->txPackets, stream->txWindowWaits,
                      stream->txWindowWaitTotalUs, stream->txWindowWaitMaxUs,
                      stream->txMaxSteadyWindowWaitUs, stream->txPaceWaits,
                      stream->txMaxSendGapUs, stream->txMaxSteadySendGapUs,
                      stream->txDuplexPackets,
                      TxPacer::duplexRateLimit(stream->duplexTxRateLimitSps, txRate),
                      TxPacer::rateLimit(stream->txOnlyRateLimitSps, txRate));

    return writeResult(sent, 0);
}

int SoapyPlutoSky::readStreamStatus(SoapySDR::Stream *handle, size_t &chanMask, int &flags,
                                    long long &timeNs, const long timeoutUs)
{
    PlutoSkyStream *stream = reinterpret_cast<PlutoSkyStream *>(handle);
    std::unique_lock<std::mutex> lock(stream->statusMutex);
    if (stream->status.empty())
    {
        if (timeoutUs <= 0) return SOAPY_SDR_TIMEOUT;
        const bool arrived = stream->statusCv.wait_for(lock, callerTimeout(timeoutUs),
                                                       [stream] { return !stream->status.empty(); });
        if (!arrived) return SOAPY_SDR_TIMEOUT;
    }

    const StatusItem item = stream->status.front();
    stream->status.pop_front();

    chanMask = item.chanMask;
    if (chanMask == 0)
        for (size_t i = 0; i < stream->channels.size(); i++) chanMask |= size_t(1) << i;
    flags = item.flags;
    timeNs = item.timeNs;
    return item.code;
}

}  // namespace PlutoSky
