// SoapySDR device for the PlutoSky VITA 49.2 streamer.

#pragma once

#include "Control.hpp"
#include "LeftoverFilter.hpp"
#include "StatusLog.hpp"
#include "Convert.hpp"
#include "Vita.hpp"
#include "TxLateness.hpp"
#include "TxPacer.hpp"
#include "UhdControls.hpp"

#include <SoapySDR/Device.hpp>
#include <SoapySDR/Types.hpp>

#include <atomic>
#include <chrono>
#include <limits>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace PlutoSky {

static const char *const kDriverKey = "plutosky";
static const size_t kDefaultMtu = 1500;
static const WireFormat kDefaultWireFormat = WireFormat::Cs12;
static const size_t kDefaultRxQueuePackets = 1024;
static const size_t kMaxDatagramBytes = 9216;
static const int kRxSocketBufferBytes = 16 * 1024 * 1024;
static const size_t kMaxStatusItems = 64;
// As many as a USRP keeps for a program that reads them only now and then.
static const size_t kMaxUhdStatusItems = 1000;
static const char *const kFrequencyComponent = "RF";
static const char *const kInternalSource = "internal";
static const char *const kTimePps = "PPS";
static const char *const kTimeCommand = "CMD";
static const char *const kCs16ScaleArg = "cs16_scale";
static const int64_t kStatusLogIntervalMs = 1000;
// How far the estimate of the board's clock can be off.
static const double kBoardClockSlackSeconds = 1e-3;
// How long after the board's clock was changed, or a stream was stopped, something
// from before that can still arrive.
static const int64_t kBoardClockSettleNs = 1000000000;

struct RxPacket {
    uint64_t ticks = 0;
    size_t samples = 0;
    size_t consumedElems = 0;
    bool endOfBurst = false;
    // Set when samples between the packet before and this one were lost.
    bool afterLoss = false;
    std::vector<uint8_t> payload;
};

struct StatusItem {
    int code = 0;
    int flags = 0;
    long long timeNs = 0;
    // The channels of the stream it is about, by their place in it. 0 for all.
    size_t chanMask = 0;
};

struct TxBurstEnd
{
    // What the daemon's consumed counter reads once the board has taken the
    // packet in, which can be well before it plays.
    uint64_t consumed = 0;
    // The tick after the burst's last sample.
    uint64_t endTicks = 0;
};

// Host time for the estimate of the board's clock.
inline int64_t steadyNs()
{
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

struct PlutoSkyStream {
    int direction = 0;
    std::vector<size_t> channels;
    WireFormat wire = kDefaultWireFormat;
    HostFormat host = HostFormat::Cs16;
    size_t mtu = kDefaultMtu;
    // The daemon side, which can outlive activation on transmit. The status
    // thread reads it while the application thread starts and stops the stream.
    std::atomic<bool> running{false};
    // Set from a failed stop request until the stream starts again. The daemon
    // may have stopped it, or may refuse to start it until a stop succeeds.
    std::atomic<bool> stopFailed{false};
    // Set when the control session that owns this stream ends unexpectedly.
    std::atomic<bool> sessionLost{false};
    // Set when the board reports that the stream stopped on its own, until it
    // starts again.
    std::atomic<bool> failed{false};
    // The board's clock, at the latest, when the daemon stream last started, and
    // the host time. A report from just before that is about the run before.
    std::atomic<uint64_t> startedTicks{0};
    std::atomic<int64_t> startedHostNs{0};
    size_t samplesPerPacket = 0;  // interleaved, as the daemon reports it
    size_t elemsPerPacket = 0;    // per channel
    size_t window = 0;
    size_t queueLimit = kDefaultRxQueuePackets;
    int64_t streamId = -1;
    SessionRef session;
    int dataPort = 0;
    // Also cleared by the status thread when it parks a starved transmit stream.
    std::atomic<bool> active{false};

    // Receive side.
    std::mutex mutex;
    std::condition_variable cv;
    std::deque<RxPacket> queue;
    // The timestamp the next packet has if no samples are lost before it. The
    // board drops samples without a gap in the packet count.
    bool haveNextTicks = false;
    uint64_t nextTicks = 0;
    uint32_t rxTicksPerSample = 1;
    // Set when a packet is dropped here because the queue is full.
    bool queueOverflowed = false;
    // Changes of the board's clock whose step in the timestamps is still to come,
    // and the host time by which it must have.
    int clockStepsExpected = 0;
    int64_t clockStepUntilNs = 0;
    // Keeps packets of the run before out of the queue.
    LeftoverFilter leftovers;
    bool accepting = false;
    // Set once a source-address/port mismatch has been logged for this stream,
    // so a stream of rejected frames does not repeat the warning.
    std::atomic<bool> sourceFilterLogged{false};
    // Elements left in a finite receive burst, when one was asked for.
    bool burstLimited = false;
    size_t burstRemaining = 0;
    bool burstStopPending = false;
    // For UHD programs: the stream was stopped with nothing left to read, and the
    // next read still has to say that it ended.
    bool endOfBurstDue = false;
    bool replacedWarned = false;

    // Transmit side. A write holds txWriteMutex, so that deactivating the
    // stream only ends its burst when no write is in progress.
    std::mutex txWriteMutex;
    int txSocket = -1;
    uint32_t txCount = 0;
    uint64_t txTicks = 0;
    bool txTicksValid = false;
    // The application gave the burst its time, so its samples keep theirs.
    bool txBurstTimed = false;
    // Every packet of the open burst so far was sent after its time.
    bool txBurstAllLate = false;
    // How long the writes of such a burst have been late, and when a late packet
    // was last sent.
    TxLateness txLateness;
    TxPacer::Time txLateSent{};
    // When the module itself last chose the time of a burst's next sample.
    int64_t txMovedMs = 0;
    // When the board last reported late packets, and how many so far.
    std::atomic<int64_t> txLateReportMs{0};
    std::atomic<uint64_t> txLateCount{0};
    std::atomic<bool> txBurstOpen{false};
    // The first tick the board can start another packet on, after everything
    // sent since the daemon stream started.
    std::atomic<uint64_t> txNextFreeTick{0};
    TxPacer txPacer;
    double duplexTxRateLimitSps = TxPacer::kRateLimitUnset;
    double txOnlyRateLimitSps = TxPacer::kDefaultTxOnlyRateLimitSps;
    size_t txPackets = 0;
    size_t txDuplexPackets = 0;
    size_t txWindowWaits = 0;
    long long txWindowWaitTotalUs = 0;
    long long txWindowWaitMaxUs = 0;
    size_t txPaceWaits = 0;
    long long txMaxSendGapUs = 0;
    long long txMaxSteadySendGapUs = 0;
    long long txMaxSteadyWindowWaitUs = 0;
    std::atomic<uint64_t> txFirstTick{0};
    // Smallest time, in microseconds, by which a sent packet's first sample
    // led the estimated board time, since the last margin report.
    std::atomic<int64_t> txMinMarginUs{std::numeric_limits<int64_t>::max()};
    // Busy wait after each pacing sleep, in ns, adapted to how late sleeps
    // wake on this host. Written by the writer thread, logged by the status
    // thread.
    std::atomic<int64_t> txSpinTailNs{75000};
    int64_t txMarginLogMs = 0;
    bool txPastStartup = false;
    bool txSendQueueWarned = false;
    TxPacer::Time txLastSent{};
    std::atomic<uint64_t> consumedTicks{0};
    // Set when the board's clock is changed: what is stamped up to this tick of
    // the old clock has played. Zero once the writer has taken note of it.
    std::atomic<uint64_t> txPlayedTicks{0};
    // Set with it: an open burst that has got no further than this tick needs a
    // new time. Zero once a write or an activation has seen to that.
    std::atomic<uint64_t> txStaleTicks{0};
    // The clock went back so far that the times of what is queued and held are no
    // more use. Until the next write.
    std::atomic<bool> txTimesForgotten{false};
    // The stream was started again while a write was still running on another
    // thread. The next one to hold txWriteMutex resets the writer's state.
    std::atomic<bool> txWriterReset{false};
    // The most the consumed counter can have read when the clock was changed. It
    // does not go back with the clock, so up to here it says nothing about
    // packets stamped by the new one.
    std::atomic<uint64_t> txStaleConsumed{0};
    // What the daemon's consumed counter reads once the board has taken in each
    // packet not yet reported as consumed. Its depth is what the window limits.
    std::deque<uint64_t> txPending;
    // Elements at the end of a write that cannot go out exactly on their own:
    // the last one of a one-channel cs8 write of odd length, or part of a bfp8
    // block. They are held in host format, per channel, and sent at the front of
    // the next write.
    std::vector<std::vector<uint8_t>> txCarry;
    size_t txCarryElems = 0;
    std::vector<std::vector<uint8_t>> txJoined;
    std::vector<const void *> txJoinedPtrs;
    // Deactivating after an end of burst parks the stream: the daemon stream
    // keeps running so the next burst starts without a stop and start, and the
    // parking thread stops it once it has stayed parked for the idle delay.
    std::mutex parkMutex;
    std::condition_variable parkCv;
    bool parked = false;
    bool closing = false;
    uint64_t parkGeneration = 0;
    std::thread parkThread;
    // Steady-clock milliseconds of the last write, and whether the stream on the
    // board waits for the next write to start it: the module stopped it because
    // writes stopped while it ran, or a UHD program has activated it.
    std::atomic<int64_t> txLastWriteMs{0};
    std::atomic<bool> txStarvedStop{false};

    // Status events.
    std::mutex statusMutex;
    std::condition_variable statusCv;
    std::deque<StatusItem> status;
    // Every end-of-burst packet not yet played, for burst acks.
    std::deque<TxBurstEnd> burstEnds;
    // Set when the stream closes, so that nothing waits for a burst to play.
    bool discardBursts = false;
    uint64_t lastLate = 0;
    uint64_t lastUnderrun = 0;
    uint64_t lastOverflow = 0;
    uint64_t lastGaps = 0;
    // What a UHD program knows about gaps in what it transmits: whether the last
    // report was an underflow and how much had played then, when the last one it was
    // told of happened, and until when the last gap lasts that the module made
    // itself. The time of the last report tells which gap an underflow belongs to.
    bool underflowTold = false;
    uint64_t underflowConsumed = 0;
    uint64_t underflowTicks = 0;
    uint64_t gapEndTicks = 0;
    uint64_t reportTicks = 0;
    StatusLogLimiter timingLog{kStatusLogIntervalMs};
    StatusLogLimiter lossLog{kStatusLogIntervalMs};

    std::vector<Sample> staging;
    std::vector<uint8_t> packet;

    ~PlutoSkyStream();
};

// One UDP socket shared by every receive stream on a device, demultiplexing
// incoming VITA packets by stream id. Frames whose source is not the board's
// address and the stream's data port are dropped; the first such rejection for
// each stream is logged.
class RxSocket {
public:
    explicit RxSocket(const std::string &boardAddr);
    ~RxSocket();

    int port() const { return port_; }
    void registerStream(int64_t streamId, std::shared_ptr<PlutoSkyStream> stream);
    void unregisterStream(const PlutoSkyStream &stream);
    void sendHello(const std::string &addr, int dataPort, int64_t streamId, uint16_t packetClass);

private:
    void loop();

    int sock_ = -1;
    int port_ = 0;
    // Source address the board's frames must come from, in network byte order,
    // and its text form for the rejection warning.
    uint32_t boardAddress_ = 0;
    std::string boardAddrText_;
    std::atomic<bool> running_{false};
    std::mutex mutex_;
    std::map<int64_t, std::shared_ptr<PlutoSkyStream>> streams_;
    std::thread thread_;
};

class SoapyPlutoSky : public SoapySDR::Device {
public:
    explicit SoapyPlutoSky(const SoapySDR::Kwargs &args);
    ~SoapyPlutoSky() override;

    std::string getDriverKey(void) const override;
    std::string getHardwareKey(void) const override;
    SoapySDR::Kwargs getHardwareInfo(void) const override;

    size_t getNumChannels(const int direction) const override;
    bool getFullDuplex(const int direction, const size_t channel) const override;

    std::vector<std::string> getStreamFormats(const int direction,
                                              const size_t channel) const override;
    std::string getNativeStreamFormat(const int direction, const size_t channel,
                                      double &fullScale) const override;
    SoapySDR::ArgInfoList getStreamArgsInfo(const int direction,
                                            const size_t channel) const override;

    SoapySDR::Stream *setupStream(const int direction, const std::string &format,
                                  const std::vector<size_t> &channels,
                                  const SoapySDR::Kwargs &args) override;
    void closeStream(SoapySDR::Stream *stream) override;
    size_t getStreamMTU(SoapySDR::Stream *stream) const override;
    int activateStream(SoapySDR::Stream *stream, const int flags, const long long timeNs,
                       const size_t numElems) override;
    int deactivateStream(SoapySDR::Stream *stream, const int flags,
                         const long long timeNs) override;
    int readStream(SoapySDR::Stream *stream, void *const *buffs, const size_t numElems, int &flags,
                   long long &timeNs, const long timeoutUs) override;
    int writeStream(SoapySDR::Stream *stream, const void *const *buffs, const size_t numElems,
                    int &flags, const long long timeNs, const long timeoutUs) override;
    int readStreamStatus(SoapySDR::Stream *stream, size_t &chanMask, int &flags, long long &timeNs,
                         const long timeoutUs) override;

    std::vector<std::string> listAntennas(const int direction,
                                          const size_t channel) const override;
    void setAntenna(const int direction, const size_t channel, const std::string &name) override;
    std::string getAntenna(const int direction, const size_t channel) const override;

    std::vector<std::string> listGains(const int direction, const size_t channel) const override;
    bool hasGainMode(const int direction, const size_t channel) const override;
    void setGainMode(const int direction, const size_t channel, const bool automatic) override;
    bool getGainMode(const int direction, const size_t channel) const override;
    void setGain(const int direction, const size_t channel, const double value) override;
    double getGain(const int direction, const size_t channel) const override;
    SoapySDR::Range getGainRange(const int direction, const size_t channel) const override;
    void setGain(const int direction, const size_t channel, const std::string &name,
                 const double value) override;
    double getGain(const int direction, const size_t channel,
                   const std::string &name) const override;
    SoapySDR::Range getGainRange(const int direction, const size_t channel,
                                 const std::string &name) const override;
    void setFrequency(const int direction, const size_t channel, const double frequency,
                      const SoapySDR::Kwargs &args) override;
    double getFrequency(const int direction, const size_t channel) const override;
    void setFrequency(const int direction, const size_t channel, const std::string &name,
                      const double frequency, const SoapySDR::Kwargs &args) override;
    double getFrequency(const int direction, const size_t channel,
                        const std::string &name) const override;
    SoapySDR::RangeList getFrequencyRange(const int direction, const size_t channel,
                                          const std::string &name) const override;
    std::vector<std::string> listFrequencies(const int direction,
                                             const size_t channel) const override;
    SoapySDR::RangeList getFrequencyRange(const int direction,
                                          const size_t channel) const override;

    void setSampleRate(const int direction, const size_t channel, const double rate) override;
    double getSampleRate(const int direction, const size_t channel) const override;
    SoapySDR::RangeList getSampleRateRange(const int direction,
                                           const size_t channel) const override;

    void setBandwidth(const int direction, const size_t channel, const double bw) override;
    double getBandwidth(const int direction, const size_t channel) const override;
    SoapySDR::RangeList getBandwidthRange(const int direction,
                                          const size_t channel) const override;

    void setMasterClockRate(const double rate) override;
    double getMasterClockRate(void) const override;
    SoapySDR::RangeList getMasterClockRates(void) const override;

    std::vector<std::string> listClockSources(void) const override;
    void setClockSource(const std::string &source) override;
    std::string getClockSource(void) const override;
    std::vector<std::string> listTimeSources(void) const override;
    void setTimeSource(const std::string &source) override;
    std::string getTimeSource(void) const override;

    bool hasHardwareTime(const std::string &what) const override;
    long long getHardwareTime(const std::string &what) const override;
    void setHardwareTime(const long long timeNs, const std::string &what) override;

    std::vector<std::string> listSensors(void) const override;
    SoapySDR::ArgInfo getSensorInfo(const std::string &key) const override;
    std::string readSensor(const std::string &key) const override;
    std::vector<std::string> listSensors(const int direction,
                                         const size_t channel) const override;
    SoapySDR::ArgInfo getSensorInfo(const int direction, const size_t channel,
                                    const std::string &key) const override;
    std::string readSensor(const int direction, const size_t channel,
                           const std::string &key) const override;

    SoapySDR::ArgInfoList getSettingInfo(void) const override;
    void writeSetting(const std::string &key, const std::string &value) override;
    std::string readSetting(const std::string &key) const override;
    SoapySDR::ArgInfoList getSettingInfo(const int direction, const size_t channel) const override;
    void writeSetting(const int direction, const size_t channel, const std::string &key,
                      const std::string &value) override;
    std::string readSetting(const int direction, const size_t channel,
                            const std::string &key) const override;

    double sampleRate(int direction) const
    {
        const SampleRates rates = ratesSnapshot();
        return direction == SOAPY_SDR_TX ? rates.txHz : rates.rxHz;
    }
    // Timebase counts between a receive sample's board timestamp and the time
    // the client sees: the receive time offset, a whole number of receive
    // samples, and the board's receive filter delay.
    long long rxOffsetTicks(const SampleRates &rates) const;
    // The timestamp to send so a sample reaches the radio at timeNs, ahead of
    // it by the board's transmit filter delay.
    uint64_t txBoardTicks(const SampleRates &rates, long long timeNs) const;

private:
    SampleRates ratesSnapshot() const;
    SampleRates knownRates() const;
    void expectClockStep(bool requested);
    void setRates(const SampleRates &rates) const;
    static Direction protoDirection(int direction);
    void applyUhdArgs(const SoapySDR::Kwargs &args);
    void checkGainElement(const std::string &name) const;
    UhdDspFrequency &uhdDsp(int direction, size_t channel) const;
    void onStatus(const plutosky::v1::StatusTick &tick);
    void onStreamStatus(const plutosky::v1::StreamStatus &status, uint64_t ticks,
                        const SampleRates &rates);
    void onSessionLost();
    void recordSendMargin(PlutoSkyStream *stream, const SampleRates &rates);
    bool estimateBoardTicks(const SampleRates &rates, double &ticks) const;
    void forgetBoardTimeEstimate();
    void restartBoardTimeEstimate(int64_t askedNs, uint64_t boardTicks);
    void readBoardTime(PlutoSkyStream *starting = nullptr, uint64_t startTicks = 0);
    static std::vector<StatusItem> takePlayedBursts(PlutoSkyStream *stream, uint64_t consumed,
                                                    uint64_t ticks, const SampleRates &rates);
    void pushStatus(PlutoSkyStream *stream, int code, int flags, long long timeNs);
    void startDaemonStream(PlutoSkyStream *stream, bool timed, uint64_t atTicks);
    void stopDaemonStream(PlutoSkyStream *stream);
    int writeStreamLocked(SoapySDR::Stream *handle, const void *const *buffs, size_t numElems,
                          int flags, long long timeNs, long timeoutUs, bool flushHeld = false);
    uint64_t untimedStartTicks(const PlutoSkyStream *stream, const SampleRates &rates);
    bool skipLatePacket(PlutoSkyStream *stream, const SampleRates &rates, double boardTicks,
                        double shortLeadTicks, bool startsWrite, bool goesOn, bool endOfBurst);
    int startStream(SoapySDR::Stream *handle, int flags, long long timeNs, size_t numElems,
                    bool ownsWriter);
    static void resetTxWriter(PlutoSkyStream *stream);
    int sendHeldBefore(SoapySDR::Stream *handle, uint64_t ticks, long timeoutUs);
    bool endQueuedBurst(PlutoSkyStream *stream);
    bool startsOnWrite(PlutoSkyStream *stream, bool ownsWriter);
    void playOutQueuedBursts(PlutoSkyStream *stream);
    void pushBurstAck(PlutoSkyStream *stream, uint64_t endTicks);
    void pushGap(PlutoSkyStream *stream, const SampleRates &rates, uint64_t fromTicks,
                 uint64_t toTicks);
    void parkOrStopStream(PlutoSkyStream *stream);
    static void discardQueuedBursts(PlutoSkyStream *stream);
    std::chrono::steady_clock::time_point queuedBurstsEnd(const PlutoSkyStream *stream) const;
    double drainLimitTicks() const;
    void parkTxStream(PlutoSkyStream *stream);
    void parkTxStreamLocked(PlutoSkyStream *stream);
    void runTxParking(PlutoSkyStream *stream);
    void stopParkedTxStream(PlutoSkyStream *stream, bool playQueued);
    void stopParkedTxStreams(bool playQueued);
    bool unparkedStreamRuns();
    void setTxEnabled(const PlutoSkyStream &stream, size_t channel, bool enabled);
    std::shared_ptr<PlutoSkyStream> lookup(int64_t streamId);
    void forgetStream(const PlutoSkyStream &stream);
    void refreshSampleRate() const;
    RxSocket &rxSocket();

    // Board timebase from the latest status tick, and the host steady clock
    // when it arrived, for estimating board time between ticks.
    std::atomic<uint64_t> statusTicks_{0};
    std::atomic<int64_t> statusHostNs_{0};
    // Board clock minus host clock, in ticks, from the least delayed recent
    // status tick, and the host time it was last updated.
    std::atomic<double> boardOffsetTicks_{0.0};
    std::atomic<int64_t> boardOffsetHostNs_{0};
    // Guards changes to the estimate, which other threads read without it.
    // Held from asking the board for its time, or setting it, until the estimate
    // follows, so that an answer from before a change cannot replace it.
    std::mutex clockRequestMutex_;
    std::mutex boardClockMutex_;
    // Largest offset the board's clock can have after it was changed, and the
    // host time until which a status tick above it was read before the change.
    double boardOffsetLimitTicks_ = 0.0;
    int64_t boardOffsetLimitUntilNs_ = 0;
    bool updateBoardClockOffset(uint64_t boardTicks, int64_t hostNs);
    // Status-thread only.
    int64_t libraryThreadCheckNs_ = 0;
    // Stream arguments a client set through writeSetting. Some clients apply
    // stream args that way instead of passing them to setupStream, so they are
    // kept here as defaults for the next stream that does not name them.
    SoapySDR::Kwargs mergeStreamSettings(const int direction,
                                         const SoapySDR::Kwargs &args) const;
    // The value in args, or fallback without one. An MTU that the board does not
    // support throws.
    size_t mtuArg(const SoapySDR::Kwargs &args, size_t fallback) const;
    static size_t rxQueueArg(const SoapySDR::Kwargs &args, size_t fallback);
    std::unique_ptr<ControlClient> control_;
    std::string serial_;
    std::string chip_;
    std::string hardwareKey_;
    long long rxTimeOffsetNs_ = 0;
    // Opened through UHD. What only such programs get is described in
    // UhdControls.hpp and where this is tested.
    bool uhdCompatibility_ = false;
    mutable std::mutex uhdMutex_;
    // The receive channels on which the program itself turned automatic gain on.
    std::vector<bool> uhdAgc_;
    mutable std::vector<UhdDspFrequency> uhdRxDsp_;
    mutable std::vector<UhdDspFrequency> uhdTxDsp_;
    size_t numChannels_ = 1;
    double minFrequencyHz_ = 70e6;
    double maxFrequencyHz_ = 6e9;
    double minBandwidthHz_ = 200e3;
    double maxBandwidthHz_ = 20e6;
    bool txCalibrated_ = true;
    double minRate_ = 0.0;
    double masterClockRate_ = 0.0;
    double maxRate_ = 0.0;
    std::vector<std::string> wireFormats_;
    std::vector<size_t> mtus_;
    // For streams that do not name their own, from the device arguments.
    WireFormat defaultWire_ = kDefaultWireFormat;
    size_t defaultMtu_ = kDefaultMtu;
    size_t defaultRxQueuePackets_ = kDefaultRxQueuePackets;
    HostFormat cs16Format_ = HostFormat::Cs16;
    double duplexTxRateLimitSps_ = TxPacer::kRateLimitUnset;
    double txOnlyRateLimitSps_ = TxPacer::kDefaultTxOnlyRateLimitSps;
    std::atomic<size_t> activeRxStreams_{0};
    bool warnedCommandTime_ = false;
    mutable std::mutex txGainMutex_;
    std::vector<double> txGainDb_;
    // The session of the stream that transmits on a channel. Empty without one.
    std::vector<SessionRef> txSessions_;

    // Timestamps on the wire count at tickRateHz, not at either sample rate.
    mutable std::mutex ratesMutex_;
    mutable SampleRates rates_;
    mutable std::mutex antennasMutex_;
    mutable std::map<int, std::map<size_t, std::string>> antennas_;
    mutable std::mutex streamSettingsMutex_;
    mutable std::map<int, std::map<std::string, std::string>> streamSettings_;

    std::unique_ptr<RxSocket> rxSocket_;
    // Held while a stream starts and while the sample rate changes, so that no
    // stream starts between a refused change and the next attempt. Taken before
    // parkMutex and clockRequestMutex_.
    std::mutex startMutex_;
    std::mutex streamsMutex_;
    // Every stream the application holds, until it closes it.
    std::vector<std::shared_ptr<PlutoSkyStream>> streams_;
};

}  // namespace PlutoSky
