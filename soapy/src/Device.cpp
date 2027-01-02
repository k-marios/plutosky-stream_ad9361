#include "Device.hpp"
#include "HardwareKey.hpp"
#include "Parse.hpp"
#include "RxTimeOffset.hpp"
#include "StreamArgs.hpp"
#include "IntegerHz.hpp"
#include "UhdControls.hpp"
#include "UhdSerial.hpp"

#include <SoapySDR/Formats.hpp>
#include <SoapySDR/Logger.hpp>
#include <SoapySDR/Time.hpp>

#include <algorithm>
#include <cstdlib>
#include <cmath>
#include <stdexcept>

namespace PlutoSky {

// The AD9361 receive gain table depends on the LO: it reaches -1..73 dB up to
// 1.3 GHz, -3..71 dB above that up to 4 GHz and -10..62 dB above 4 GHz. The
// daemon clamps a request to the active table, so the module advertises their
// union.
static const double kRxGainMinDb = -10.0;
static const double kRxGainMaxDb = 73.0;
static const double kRxGainStepDb = 1.0;
static const double kTxGainMinDb = 0.0;
static const double kTxGainMaxDb = 89.75;
static const double kTxGainStepDb = 0.25;
static const long long kNsPerSecond = 1000000000LL;
// SoapyUHD adds this to the arguments of every device it opens.
static const char *const kUhdTypeArg = "type";
static const char *const kUhdTypeSoapy = "soapy";
// The RFIC's maximum interface rate, the largest clock a USRP application
// would set. It is the same on every model in the family.
static const double kMasterClockMaxHz = 61.44e6;

static int parsePortArg(const std::string &text, const char *name)
{
    try
    {
        return static_cast<int>(parseInteger(text, name, 1, 65535));
    }
    catch (const std::exception &error)
    {
        throw std::runtime_error(std::string("plutosky: ") + error.what());
    }
}

Direction SoapyPlutoSky::protoDirection(int direction)
{
    return direction == SOAPY_SDR_RX ? plutosky::v1::DIRECTION_RX : plutosky::v1::DIRECTION_TX;
}

SoapyPlutoSky::SoapyPlutoSky(const SoapySDR::Kwargs &args)
{
    std::string addr;
    int port = kDefaultControlPort;

    const auto addrArg = args.find("addr");
    if (addrArg != args.end()) addr = addrArg->second;
    const auto portArg = args.find("port");
    if (portArg != args.end()) port = parsePortArg(portArg->second, "port");
    const auto serialArg = args.find("serial");
    const std::string wantedSerial = serialArg != args.end() ? serialArg->second : std::string();

    if (addr.empty())
    {
        int discoveryPort = kDiscoveryPort;
        const auto discoveryArg = args.find("discovery_port");
        if (discoveryArg != args.end())
            discoveryPort = parsePortArg(discoveryArg->second, "discovery_port");
        const auto found = discover(kDiscoveryTimeoutUs, discoveryPort);
        if (found.empty()) throw std::runtime_error("plutosky: no daemon answered the discovery probe");
        const auto board = std::find_if(found.begin(), found.end(),
                                        [&wantedSerial](const DiscoveryResult &result) {
                                            return serialMatches(wantedSerial,
                                                                 result.reply.serial());
                                        });
        if (board == found.end())
        {
            throw std::runtime_error("plutosky: no board with serial " + wantedSerial
                                     + " answered the discovery probe");
        }
        addr = board->addr;
        if (board->reply.control_port() != 0)
        {
            port = static_cast<int>(board->reply.control_port());
        }
    }

    // UHD applications expect sc16 at full 16-bit scale, as every USRP gives it.
    const auto typeArg = args.find(kUhdTypeArg);
    if (typeArg != args.end() && typeArg->second == kUhdTypeSoapy)
    {
        cs16Format_ = HostFormat::Cs16Msb;
        uhdCompatibility_ = true;
        applyUhdArgs(args);
    }
    const auto scaleArg = args.find(kCs16ScaleArg);
    if (scaleArg != args.end() && !cs16FormatFromScale(scaleArg->second, cs16Format_))
    {
        throw std::runtime_error("plutosky: cs16_scale must be 12 or 16");
    }
    const auto wireArg = args.find("wire");
    if (wireArg != args.end() && !wireFormatFromName(wireArg->second, defaultWire_))
    {
        throw std::runtime_error("plutosky: unknown wire format " + wireArg->second);
    }
    defaultRxQueuePackets_ = rxQueueArg(args, kDefaultRxQueuePackets);
    if (args.count("tx_send_rate_multiplier") || args.count("tx_pace_headroom"))
        throw std::runtime_error("plutosky: TX send-rate multipliers are removed; use duplex_tx_rate_limit_sps");
    const auto rateLimitArg = args.find("duplex_tx_rate_limit_sps");
    if (rateLimitArg != args.end())
        duplexTxRateLimitSps_ = TxPacer::parseRateLimit(rateLimitArg->second,
                                                        "duplex_tx_rate_limit_sps");
    const auto txOnlyLimitArg = args.find("tx_only_rate_limit_sps");
    if (txOnlyLimitArg != args.end())
        txOnlyRateLimitSps_ = TxPacer::parseRateLimit(txOnlyLimitArg->second,
                                                      "tx_only_rate_limit_sps");

    control_.reset(new ControlClient(addr, port));
    control_->setStatusHandler(
        [this](const plutosky::v1::StatusTick &tick) { this->onStatus(tick); });
    control_->setSessionLostHandler([this] { this->onSessionLost(); });

    const BoardInfo &info = control_->info();
    serial_ = info.serial;
    if (!serialMatches(wantedSerial, serial_))
    {
        throw std::runtime_error("plutosky: the board at " + addr + " has serial " + serial_
                                 + ", not " + wantedSerial);
    }
    chip_ = info.chip;
    // Some UHD programs look for a USRP's model in this name, and a serial can hold
    // one by chance.
    hardwareKey_ = hardwareKey(args, uhdCompatibility_ ? std::string() : serial_);
    rxTimeOffsetNs_ = parseRxTimeOffsetNs(args);
    numChannels_ = info.channels;
    const BoardRanges ranges = boardRanges(info);
    minFrequencyHz_ = ranges.minFrequencyHz;
    maxFrequencyHz_ = ranges.maxFrequencyHz;
    minBandwidthHz_ = ranges.minBandwidthHz;
    maxBandwidthHz_ = ranges.maxBandwidthHz;
    // A daemon that predates the capability block cannot say whether its
    // transmit interface is aligned, so only a daemon that reports its model
    // is trusted to gate transmit.
    txCalibrated_ = info.chip.empty() ? true : info.txCalibrated;
    if (!txCalibrated_)
    {
        SoapySDR::log(SOAPY_SDR_WARNING,
                      "plutosky: the TX LVDS interface is not calibrated, transmit streams "
                      "will be refused");
    }
    txGainDb_.assign(numChannels_, kTxGainMinDb);
    txSessions_.assign(numChannels_, SessionRef());
    uhdAgc_.assign(numChannels_, false);
    uhdRxDsp_.assign(numChannels_, UhdDspFrequency(1.0));
    uhdTxDsp_.assign(numChannels_, UhdDspFrequency(-1.0));
    minRate_ = info.minRate;
    maxRate_ = info.maxRate;
    wireFormats_ = info.formats;
    mtus_ = info.mtus;
    if (wireFormats_.empty()) wireFormats_.push_back("cs12");
    if (mtus_.empty()) mtus_.push_back(kDefaultMtu);
    if (args.count("mtu")) defaultMtu_ = mtuArg(args, kDefaultMtu);

    try
    {
        refreshSampleRate();
    }
    catch (const std::exception &error)
    {
        // After a sample-rate change that failed, the board has no valid rate
        // until one is set, which takes an open device.
        SoapySDR::logf(SOAPY_SDR_WARNING,
                       "%s; the board has no valid sample rate until one is set", error.what());
    }
}

// The arguments a UHD program gives a USRP for what it can also set later. All
// others, such as those for a USRP's network link, mean nothing here.
void SoapyPlutoSky::applyUhdArgs(const SoapySDR::Kwargs &args)
{
    const auto clockSource = args.find("clock_source");
    if (clockSource != args.end()) setClockSource(clockSource->second);
    const auto timeSource = args.find("time_source");
    if (timeSource != args.end()) setTimeSource(timeSource->second);
    const auto masterClock = args.find("master_clock_rate");
    if (masterClock == args.end()) return;
    double rate = 0.0;
    try
    {
        rate = parseFiniteDouble(masterClock->second, "master_clock_rate");
    }
    catch (const std::exception &error)
    {
        throw std::runtime_error(std::string("plutosky: ") + error.what());
    }
    setMasterClockRate(rate);
}

SoapyPlutoSky::~SoapyPlutoSky()
{
    // A stream the application left open may still have a parking thread,
    // which can make control requests. Stop those threads before the control
    // client goes away.
    std::vector<std::shared_ptr<PlutoSkyStream>> streams;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        streams = streams_;
    }
    for (const auto &stream : streams)
    {
        discardQueuedBursts(stream.get());
        {
            std::lock_guard<std::mutex> park(stream->parkMutex);
            stream->closing = true;
            stream->parked = false;
        }
        stream->parkCv.notify_all();
        if (stream->parkThread.joinable()) stream->parkThread.join();
    }
    rxSocket_.reset();
    // The session thread uses control_, which reset() clears before it destroys
    // the client.
    control_->shutdown();
    control_.reset();
}

std::string SoapyPlutoSky::getDriverKey(void) const
{
    return kDriverKey;
}

std::string SoapyPlutoSky::getHardwareKey(void) const
{
    return hardwareKey_;
}

SoapySDR::Kwargs SoapyPlutoSky::getHardwareInfo(void) const
{
    SoapySDR::Kwargs info;
    info["serial"] = uhdCompatibility_ ? uhdSerialAlias(serial_) : serial_;
    if (uhdCompatibility_) info["plutosky_serial"] = serial_;
    info["addr"] = control_->addr();
    info["control_port"] = std::to_string(control_->port());
    info["daemon_version"] = control_->info().version;
    if (!chip_.empty()) info["chip"] = chip_;
    info["tx_calibrated"] = txCalibrated_ ? "true" : "false";
    std::string formats;
    for (const auto &name : wireFormats_)
    {
        if (!formats.empty()) formats += ",";
        formats += name;
    }
    info["wire_formats"] = formats;
    std::string mtus;
    for (const auto mtu : mtus_)
    {
        if (!mtus.empty()) mtus += ",";
        mtus += std::to_string(mtu);
    }
    info["mtus"] = mtus;
    return info;
}

size_t SoapyPlutoSky::getNumChannels(const int) const
{
    return numChannels_;
}

bool SoapyPlutoSky::getFullDuplex(const int, const size_t) const
{
    return true;
}

long long SoapyPlutoSky::rxOffsetTicks(const SampleRates &rates) const
{
    return rxTimeOffsetSamples(rxTimeOffsetNs_, rates.rxHz) * rates.rxTicksPerSample
         + rates.rxDelayTicks;
}

uint64_t SoapyPlutoSky::txBoardTicks(const SampleRates &rates, long long timeNs) const
{
    // The timebase starts at zero, so a negative time is simply in the past.
    // The board must see it as late rather than as a count near 2^64.
    const long long ticks = SoapySDR::timeNsToTicks(timeNs, rates.tickRateHz)
                          - static_cast<long long>(rates.txDelayTicks);
    return ticks < 0 ? 0 : static_cast<uint64_t>(ticks);
}

SampleRates SoapyPlutoSky::ratesSnapshot() const
{
    std::lock_guard<std::mutex> lock(ratesMutex_);
    return rates_;
}

void SoapyPlutoSky::setRates(const SampleRates &rates) const
{
    std::lock_guard<std::mutex> lock(ratesMutex_);
    rates_ = rates;
}

void SoapyPlutoSky::refreshSampleRate() const
{
    const SampleRates rates = control_->sampleRates();
    setRates(rates);
}

// The rates for converting a time. Throws if the board has no valid rate.
SampleRates SoapyPlutoSky::knownRates() const
{
    if (ratesSnapshot().tickRateHz == 0) refreshSampleRate();
    const SampleRates rates = ratesSnapshot();
    if (rates.tickRateHz == 0) throw std::runtime_error("plutosky: the sample rate is not known");
    return rates;
}

std::vector<std::string> SoapyPlutoSky::listAntennas(const int direction, const size_t) const
{
    return control_->antennas(protoDirection(direction));
}

void SoapyPlutoSky::setAntenna(const int direction, const size_t channel, const std::string &name)
{
    // Some clients and some UHD paths send NONE as a placeholder meaning "leave the
    // antenna alone". Failing that would discard the rest of a settings apply.
    if (name.empty() || name == "NONE" || name == "none") return;
    if (uhdCompatibility_ && isUsrpAntenna(name))
    {
        // Not the port with that name: the channel decides which one it is.
        SoapySDR::logf(SOAPY_SDR_INFO, "plutosky: antenna %s asked for, %s channel %zu has only %s",
                       name.c_str(), direction == SOAPY_SDR_RX ? "receive" : "transmit", channel,
                       getAntenna(direction, channel).c_str());
        return;
    }
    const std::string applied = control_->setAntenna(protoDirection(direction), channel, name);
    std::lock_guard<std::mutex> lock(antennasMutex_);
    antennas_[direction][channel] = applied;
}

std::string SoapyPlutoSky::getAntenna(const int direction, const size_t channel) const
{
    {
        std::lock_guard<std::mutex> lock(antennasMutex_);
        const auto byDir = antennas_.find(direction);
        if (byDir != antennas_.end())
        {
            const auto byChan = byDir->second.find(channel);
            if (byChan != byDir->second.end()) return byChan->second;
        }
    }
    const auto names = listAntennas(direction, channel);
    return names.empty() ? std::string() : names.front();
}

std::vector<std::string> SoapyPlutoSky::listGains(const int, const size_t) const
{
    // The AD9361 exposes one overall receive gain here, not separate LNA,
    // mixer and PGA stages. A second "PGA" element would only duplicate the
    // global gain slider in some client applications.
    if (!uhdCompatibility_) return std::vector<std::string>();
    return std::vector<std::string>(1, kUhdGainElement);
}

bool SoapyPlutoSky::hasGainMode(const int direction, const size_t) const
{
    return direction == SOAPY_SDR_RX;
}

void SoapyPlutoSky::setGainMode(const int direction, const size_t channel, const bool automatic)
{
    std::string mode = "manual";
    if (automatic)
    {
        // The standard API only says "automatic"; keep the AGC variant the
        // channel is already using.
        mode = "slow_attack";
        try
        {
            if (control_->gainMode(protoDirection(direction), channel) == "fast_attack")
                mode = "fast_attack";
        }
        catch (const std::exception &)
        {
        }
    }
    writeSetting(direction, channel, "gain_mode", mode);
    if (!uhdCompatibility_) return;
    std::lock_guard<std::mutex> lock(uhdMutex_);
    uhdAgc_.at(channel) = automatic;
}

bool SoapyPlutoSky::getGainMode(const int direction, const size_t channel) const
{
    if (direction != SOAPY_SDR_RX) return false;
    if (uhdCompatibility_)
    {
        // The board can start in automatic gain. A USRP does not, and UHD would
        // warn that the first gain request is ignored, which it is not.
        std::lock_guard<std::mutex> lock(uhdMutex_);
        return uhdAgc_.at(channel);
    }
    try
    {
        return control_->gainMode(protoDirection(direction), channel) != "manual";
    }
    catch (const std::exception &)
    {
        // Older daemons have no GetGainMode; report the conservative mode.
        return false;
    }
}

void SoapyPlutoSky::setGain(const int direction, const size_t channel, const double value)
{
    if (direction == SOAPY_SDR_TX)
    {
        if (!std::isfinite(value) || value < kTxGainMinDb || value > kTxGainMaxDb)
            throw std::runtime_error("plutosky: TX gain must be between 0 and 89.75 dB");
        std::lock_guard<std::mutex> lock(txGainMutex_);
        if (channel >= txGainDb_.size())
            throw std::runtime_error("plutosky: no channel " + std::to_string(channel) +
                                     ": the board has " + std::to_string(txGainDb_.size()));
        const double gain = std::round(value / kTxGainStepDb) * kTxGainStepDb;
        control_->setGain(plutosky::v1::DIRECTION_TX, channel,
                          control_->sessionOpen(txSessions_.at(channel)) ? gain : kTxGainMinDb);
        txGainDb_.at(channel) = gain;
        return;
    }
    control_->setGain(protoDirection(direction), channel, value);
}

double SoapyPlutoSky::getGain(const int direction, const size_t channel) const
{
    if (direction == SOAPY_SDR_TX)
    {
        // Report the daemon's live attenuation; the cached value is only the
        // host's requested gain and is per-process.
        return control_->gain(plutosky::v1::DIRECTION_TX, channel);
    }
    return control_->gain(protoDirection(direction), channel);
}

void SoapyPlutoSky::setTxEnabled(const PlutoSkyStream &stream, size_t channel, bool enabled)
{
    std::lock_guard<std::mutex> lock(txGainMutex_);
    control_->setStreamTxGain(stream.session, channel,
                              enabled ? txGainDb_.at(channel) : kTxGainMinDb, !enabled);
    txSessions_.at(channel) = enabled ? stream.session : SessionRef();
}

SoapySDR::Range SoapyPlutoSky::getGainRange(const int direction, const size_t) const
{
    if (direction == SOAPY_SDR_TX) return SoapySDR::Range(kTxGainMinDb, kTxGainMaxDb, kTxGainStepDb);
    return SoapySDR::Range(kRxGainMinDb, kRxGainMaxDb, kRxGainStepDb);
}

// Only UHD programs get a named gain stage. The SoapySDR base class forwards a
// named call to the global gain, which would hide a bogus element name, so reject
// them explicitly.
void SoapyPlutoSky::checkGainElement(const std::string &name) const
{
    if (!uhdCompatibility_ || name != kUhdGainElement)
        throw std::runtime_error("plutosky: no named gain element " + name);
}

void SoapyPlutoSky::setGain(const int direction, const size_t channel, const std::string &name,
                            const double value)
{
    checkGainElement(name);
    if (!std::isfinite(value)) throw std::runtime_error("plutosky: the gain must be a number");
    if (direction == SOAPY_SDR_RX)
    {
        // UHD tells the program that automatic gain ignores this. If the program
        // has not turned that on itself, asking for a gain turns it off.
        if (getGainMode(direction, channel)) return;
        setGainMode(direction, channel, false);
    }
    // UHD limits a named gain only when the program does not name it.
    const SoapySDR::Range range = getGainRange(direction, channel);
    setGain(direction, channel, std::min(range.maximum(), std::max(range.minimum(), value)));
}

double SoapyPlutoSky::getGain(const int direction, const size_t channel,
                              const std::string &name) const
{
    checkGainElement(name);
    if (direction == SOAPY_SDR_RX) return getGain(direction, channel);
    // The gain on the board is the lowest until a stream transmits, but a UHD
    // program that has just set one expects to read that.
    std::lock_guard<std::mutex> lock(txGainMutex_);
    return txGainDb_.at(channel);
}

SoapySDR::Range SoapyPlutoSky::getGainRange(const int direction, const size_t channel,
                                            const std::string &name) const
{
    checkGainElement(name);
    return getGainRange(direction, channel);
}

static bool boolSetting(const std::string &value, const char *key)
{
    if (value == "true" || value == "1") return true;
    if (value == "false" || value == "0") return false;
    throw std::runtime_error(std::string("plutosky: ") + key + " must be true or false");
}

static SoapySDR::ArgInfo boolArg(const std::string &key, const std::string &name,
                                 const std::string &description, bool value)
{
    SoapySDR::ArgInfo info;
    info.key = key;
    info.name = name;
    info.description = description;
    info.type = SoapySDR::ArgInfo::BOOL;
    info.value = value ? "true" : "false";
    return info;
}

void SoapyPlutoSky::setFrequency(const int direction, const size_t channel, const double frequency,
                                 const SoapySDR::Kwargs &)
{
    control_->setFrequency(protoDirection(direction), channel,
                           static_cast<uint64_t>(integerHz(frequency, "frequency")));
}

double SoapyPlutoSky::getFrequency(const int direction, const size_t channel) const
{
    return static_cast<double>(control_->frequency(protoDirection(direction), channel));
}

std::vector<std::string> SoapyPlutoSky::listFrequencies(const int, const size_t) const
{
    std::vector<std::string> names(1, kFrequencyComponent);
    if (uhdCompatibility_) names.push_back(kUhdDspComponent);
    return names;
}

UhdDspFrequency &SoapyPlutoSky::uhdDsp(const int direction, const size_t channel) const
{
    return (direction == SOAPY_SDR_RX ? uhdRxDsp_ : uhdTxDsp_).at(channel);
}

SoapySDR::RangeList SoapyPlutoSky::getFrequencyRange(const int, const size_t) const
{
    return SoapySDR::RangeList(1, SoapySDR::Range(minFrequencyHz_, maxFrequencyHz_));
}

static void checkFrequencyComponent(const std::string &name)
{
    if (name != kFrequencyComponent)
    {
        throw std::runtime_error("plutosky: no tunable component " + name);
    }
}

void SoapyPlutoSky::setFrequency(const int direction, const size_t channel, const std::string &name,
                                 const double frequency, const SoapySDR::Kwargs &args)
{
    if (!uhdCompatibility_)
    {
        checkFrequencyComponent(name);
        setFrequency(direction, channel, frequency, args);
        return;
    }
    std::lock_guard<std::mutex> lock(uhdMutex_);
    UhdDspFrequency &dsp = uhdDsp(direction, channel);
    if (name != kUhdDspComponent)
    {
        checkFrequencyComponent(name);
        setFrequency(direction, channel, frequency, args);
        dsp.reset(frequency);
        return;
    }
    if (!std::isfinite(frequency))
        throw std::runtime_error("plutosky: the frequency offset must be a number");
    if (dsp.offset() == frequency) return;
    const double from = getFrequency(direction, channel);
    const double to = dsp.target(from, frequency, minFrequencyHz_, maxFrequencyHz_);
    if (!dsp.moves(from, to)) return;
    setFrequency(direction, channel, to, args);
    dsp.moved(from, getFrequency(direction, channel), to);
}

double SoapyPlutoSky::getFrequency(const int direction, const size_t channel,
                                   const std::string &name) const
{
    if (!uhdCompatibility_)
    {
        checkFrequencyComponent(name);
        return getFrequency(direction, channel);
    }
    std::lock_guard<std::mutex> lock(uhdMutex_);
    const UhdDspFrequency &dsp = uhdDsp(direction, channel);
    if (name == kUhdDspComponent) return dsp.offset();
    checkFrequencyComponent(name);
    return dsp.nominalLo(getFrequency(direction, channel));
}

SoapySDR::RangeList SoapyPlutoSky::getFrequencyRange(const int direction, const size_t channel,
                                                     const std::string &name) const
{
    // UHD adds this range to the LO's. The offset does not reach further.
    if (uhdCompatibility_ && name == kUhdDspComponent)
        return SoapySDR::RangeList(1, SoapySDR::Range(0.0, 0.0));
    checkFrequencyComponent(name);
    return getFrequencyRange(direction, channel);
}

void SoapyPlutoSky::setSampleRate(const int direction, const size_t, const double rate)
{
    const uint32_t hz = integerHz32(rate, "sample rate");
    std::lock_guard<std::mutex> starting(startMutex_);
    const uint32_t oldTickRateHz = ratesSnapshot().tickRateHz;
    const auto request = [&] { return control_->setSampleRate(protoDirection(direction), hz); };
    SampleRates rates;
    try
    {
        rates = request();
    }
    catch (const RefusedError &)
    {
        // The daemon refuses a rate change while any stream runs, parked ones
        // included, but accepts the rate in force. So parked streams are stopped
        // only now, and only if no other stream is in the way.
        if (unparkedStreamRuns()) throw;
        stopParkedTxStreams(true);
        rates = request();
    }
    setRates(rates);
    // The estimate counts in ticks of the old rate.
    if (rates.tickRateHz != oldTickRateHz) readBoardTime();
}

double SoapyPlutoSky::getSampleRate(const int direction, const size_t) const
{
    refreshSampleRate();
    return sampleRate(direction);
}

SoapySDR::RangeList SoapyPlutoSky::getSampleRateRange(const int, const size_t) const
{
    return SoapySDR::RangeList(1, SoapySDR::Range(minRate_, maxRate_));
}

void SoapyPlutoSky::setBandwidth(const int direction, const size_t channel, const double bw)
{
    double wanted = bw;
    if (uhdCompatibility_)
    {
        // GNU Radio's blocks have 0 for the filter that the device has by default.
        if (bw == 0.0) return;
        // A USRP takes the nearest bandwidth it has.
        wanted = std::min(maxBandwidthHz_, std::max(minBandwidthHz_, bw));
        if (wanted != bw)
            SoapySDR::logf(SOAPY_SDR_WARNING,
                           "plutosky: a bandwidth of %.0f Hz is out of range, %.0f Hz is set", bw,
                           wanted);
    }
    control_->setBandwidth(protoDirection(direction), channel, integerHz32(wanted, "bandwidth"));
}

double SoapyPlutoSky::getBandwidth(const int direction, const size_t channel) const
{
    return static_cast<double>(control_->bandwidth(protoDirection(direction), channel));
}

SoapySDR::RangeList SoapyPlutoSky::getBandwidthRange(const int, const size_t) const
{
    return SoapySDR::RangeList(1, SoapySDR::Range(minBandwidthHz_, maxBandwidthHz_));
}

// The board has no master clock apart from the rate its timebase counts at. A requested rate
// is stored and reported back so applications written for USRPs can set one,
// and it changes nothing on the board.
void SoapyPlutoSky::setMasterClockRate(const double rate)
{
    if (!(rate > 0.0))
    {
        throw std::runtime_error("plutosky: master clock rate must be positive");
    }
    masterClockRate_ = rate;
}

double SoapyPlutoSky::getMasterClockRate(void) const
{
    if (masterClockRate_ > 0.0) return masterClockRate_;
    refreshSampleRate();
    return ratesSnapshot().tickRateHz;
}

SoapySDR::RangeList SoapyPlutoSky::getMasterClockRates(void) const
{
    return SoapySDR::RangeList(1, SoapySDR::Range(minRate_, kMasterClockMaxHz));
}

std::vector<std::string> SoapyPlutoSky::listClockSources(void) const
{
    return std::vector<std::string>(1, kInternalSource);
}

void SoapyPlutoSky::setClockSource(const std::string &source)
{
    if (source != kInternalSource)
    {
        throw std::runtime_error("plutosky: clock source " + source + " is not available");
    }
}

std::string SoapyPlutoSky::getClockSource(void) const
{
    return kInternalSource;
}

std::vector<std::string> SoapyPlutoSky::listTimeSources(void) const
{
    return std::vector<std::string>(1, kInternalSource);
}

void SoapyPlutoSky::setTimeSource(const std::string &source)
{
    // On a USRP, "none" is a clock that no pulse sets, as the board's is.
    if (uhdCompatibility_ && source == "none") return;
    if (source != kInternalSource)
    {
        throw std::runtime_error("plutosky: time source " + source + " is not available");
    }
}

std::string SoapyPlutoSky::getTimeSource(void) const
{
    return kInternalSource;
}

bool SoapyPlutoSky::hasHardwareTime(const std::string &what) const
{
    return what.empty();
}

// There is no PPS input. For "PPS" the whole seconds of the timebase stand in
// for one, so code that waits for a PPS edge sees one every second.
long long SoapyPlutoSky::getHardwareTime(const std::string &what) const
{
    const SampleRates rates = knownRates();
    const auto ticks = static_cast<long long>(control_->hardwareTime());
    const long long timeNs = SoapySDR::ticksToTimeNs(ticks, rates.tickRateHz);
    if (what == kTimePps) return timeNs - timeNs % kNsPerSecond;
    return timeNs;
}

static void raiseTo(std::atomic<uint64_t> &value, const uint64_t least)
{
    uint64_t current = value.load();
    while (current < least && !value.compare_exchange_weak(current, least)) {}
}

// Tells the receive streams that a step in their timestamps is the change of the
// clock. That holds from before the request until a step is seen or, once the
// request is over, until every packet from before it must have arrived.
void SoapyPlutoSky::expectClockStep(const bool requested)
{
    std::lock_guard<std::mutex> lock(streamsMutex_);
    for (const auto &stream : streams_)
    {
        if (requested) stream->startedTicks.store(0);
        if (stream->direction != SOAPY_SDR_RX) continue;
        std::lock_guard<std::mutex> receive(stream->mutex);
        if (requested)
        {
            stream->leftovers.forget();
            if (steadyNs() >= stream->clockStepUntilNs) stream->clockStepsExpected = 0;
            stream->clockStepsExpected++;
            stream->clockStepUntilNs = std::numeric_limits<int64_t>::max();
        }
        else stream->clockStepUntilNs = steadyNs() + kBoardClockSettleNs;
    }
}

// "PPS" sets the time immediately. "CMD" is UHD's command time, which never
// moves the timebase because timed commands are not supported.
void SoapyPlutoSky::setHardwareTime(const long long timeNs, const std::string &what)
{
    if (what == kTimeCommand)
    {
        if (timeNs != 0 && !warnedCommandTime_)
        {
            SoapySDR::log(SOAPY_SDR_WARNING,
                          "plutosky: timed commands are not supported, they apply immediately");
            warnedCommandTime_ = true;
        }
        return;
    }
    const SampleRates rates = knownRates();
    double oldTicks = 0.0;
    const bool oldKnown = estimateBoardTicks(rates, oldTicks);
    forgetBoardTimeEstimate();
    int64_t askedNs = 0;
    uint64_t newTicks = 0;
    try
    {
        std::lock_guard<std::mutex> clock(clockRequestMutex_);
        expectClockStep(true);
        askedNs = steadyNs();
        newTicks = control_->setHardwareTime(
            static_cast<uint64_t>(SoapySDR::timeNsToTicks(timeNs, rates.tickRateHz)));
        // The old clock ran on until the board took the request.
        oldTicks += (steadyNs() - askedNs) * rates.tickRateHz / kNsPerSecond;
        restartBoardTimeEstimate(askedNs, newTicks);
    }
    catch (...)
    {
        expectClockStep(false);
        throw;
    }
    expectClockStep(false);

    std::vector<std::shared_ptr<PlutoSkyStream>> streams;
    {
        std::lock_guard<std::mutex> lock(streamsMutex_);
        for (const auto &stream : streams_)
            if (stream->direction == SOAPY_SDR_TX) streams.push_back(stream);
    }
    // What had played by the old clock can no longer be told from its
    // timestamps. Report it now, and let the writer free its place in the window.
    const uint64_t playedTicks = oldKnown
        ? static_cast<uint64_t>(std::max(0.0, oldTicks + kBoardClockSlackSeconds * rates.tickRateHz))
        : 0;
    for (const auto &stream : streams)
    {
        for (const auto &item : takePlayedBursts(stream.get(), std::numeric_limits<uint64_t>::max(),
                                                 playedTicks, rates))
            pushStatus(stream.get(), item.code, item.flags, item.timeNs);
        {
            std::lock_guard<std::mutex> lock(stream->statusMutex);
            stream->underflowTicks = stream->gapEndTicks = 0;
        }
        // The clock can change twice between two writes.
        raiseTo(stream->txPlayedTicks, playedTicks);
        raiseTo(stream->txStaleTicks, std::max(playedTicks, newTicks));
        // The counter adds the samples of all channels to the timestamp, which
        // takes it past the end of the last packet.
        raiseTo(stream->txStaleConsumed,
                stream->txNextFreeTick.load() + stream->samplesPerPacket);
    }

    // What a deactivated stream has queued is stamped by the old clock and
    // could hold up the next burst. This follows the request so that it does
    // not delay the new time, and the time is set even if it fails.
    try
    {
        stopParkedTxStreams(false);
    }
    catch (const std::exception &error)
    {
        SoapySDR::logf(SOAPY_SDR_WARNING, "plutosky: stopping parked TX stream failed: %s",
                       error.what());
    }

    // An active stream still plays its queue, and the next untimed burst stays
    // behind it. If the queue had played, its end means nothing on the new
    // clock. After a long step back the queue holds up everything until the old
    // time comes round again, and forgetting it lets deactivation discard it.
    const bool shortStep = oldKnown && static_cast<double>(newTicks) > oldTicks - rates.tickRateHz;
    for (const auto &stream : streams)
    {
        if (!shortStep) stream->txTimesForgotten.store(true);
        if (!shortStep || stream->txNextFreeTick.load() <= playedTicks)
            stream->txNextFreeTick.store(0);
    }
}

std::vector<std::string> SoapyPlutoSky::listSensors(void) const
{
    std::vector<std::string> keys;
    keys.push_back("temperature_c");
    keys.push_back("rx_lo_locked");
    keys.push_back("tx_lo_locked");
    keys.push_back("fir_factor");
    keys.push_back("fir_taps");
    return keys;
}

SoapySDR::ArgInfo SoapyPlutoSky::getSensorInfo(const std::string &key) const
{
    SoapySDR::ArgInfo info;
    info.key = key;
    info.name = key;
    if (key == "temperature_c")
    {
        info.type = SoapySDR::ArgInfo::FLOAT;
        info.units = "C";
        info.description = "RFIC die temperature";
    }
    else if (key == "fir_factor")
    {
        info.type = SoapySDR::ArgInfo::INT;
        info.description = "RX FIR decimation factor";
    }
    else if (key == "fir_taps")
    {
        info.type = SoapySDR::ArgInfo::STRING;
        info.description = "RX FIR coefficients, comma separated";
    }
    else
    {
        info.type = SoapySDR::ArgInfo::BOOL;
        info.description = "Synthesizer lock";
    }
    return info;
}

std::string SoapyPlutoSky::readSensor(const std::string &key) const
{
    const Sensors sensors = control_->sensors();
    if (key == "temperature_c") return std::to_string(sensors.temperatureC);
    if (key == "rx_lo_locked") return sensors.rxLoLocked ? "true" : "false";
    if (key == "tx_lo_locked") return sensors.txLoLocked ? "true" : "false";
    if (key == "tx_rf_enabled") return sensors.txRfEnabled ? "true" : "false";
    if (key == "fir_factor" || key == "fir_taps")
    {
        HardwareState hardware;
        try
        {
            hardware = control_->hardware();
        }
        catch (const std::exception &)
        {
            return std::string();
        }
        if (key == "fir_factor") return std::to_string(hardware.firFactor);
        std::string taps;
        for (size_t i = 0; i < hardware.firTaps.size(); i++)
        {
            if (i != 0) taps += ',';
            taps += std::to_string(hardware.firTaps[i]);
        }
        return taps;
    }
    return std::string();
}

std::vector<std::string> SoapyPlutoSky::listSensors(const int direction, const size_t) const
{
    std::vector<std::string> keys;
    if (direction == SOAPY_SDR_RX) keys.push_back("rssi");
    keys.push_back("lo_locked");
    return keys;
}

SoapySDR::ArgInfo SoapyPlutoSky::getSensorInfo(const int, const size_t,
                                               const std::string &key) const
{
    SoapySDR::ArgInfo info;
    info.key = key;
    info.name = key;
    if (key == "rssi")
    {
        info.type = SoapySDR::ArgInfo::FLOAT;
        info.units = "dB";
        info.description = "Level at the receive port in dB below a fixed reference; lower is "
                           "stronger";
    }
    else
    {
        info.type = SoapySDR::ArgInfo::BOOL;
        info.description = "Synthesizer lock for this direction";
    }
    return info;
}

std::string SoapyPlutoSky::readSensor(const int direction, const size_t channel,
                                      const std::string &key) const
{
    if (key == "lo_locked")
    {
        return readSensor(direction == SOAPY_SDR_RX ? "rx_lo_locked" : "tx_lo_locked");
    }
    const Sensors sensors = control_->sensors();
    if (direction == SOAPY_SDR_RX && key == "rssi")
    {
        if (channel >= sensors.rssiDbfs.size()) return std::string();
        return std::to_string(sensors.rssiDbfs[channel]);
    }
    return std::string();
}

SoapySDR::ArgInfoList SoapyPlutoSky::getSettingInfo(void) const
{
    // Some clients discover device arguments through the device-wide call, not
    // the per-channel one. Serve the receive settings so the gain mode (and
    // the control settings added later) show up in its device arguments list.
    return getSettingInfo(SOAPY_SDR_RX, 0);
}

void SoapyPlutoSky::writeSetting(const std::string &key, const std::string &value)
{
    writeSetting(SOAPY_SDR_RX, 0, key, value);
}

std::string SoapyPlutoSky::readSetting(const std::string &key) const
{
    return readSetting(SOAPY_SDR_RX, 0, key);
}

SoapySDR::ArgInfoList SoapyPlutoSky::getSettingInfo(const int direction,
                                                    const size_t channel) const
{
    SoapySDR::ArgInfoList settings;
    if (direction != SOAPY_SDR_RX) return settings;
    SoapySDR::ArgInfo mode;
    mode.key = "gain_mode";
    mode.name = "Gain mode";
    mode.description = "RFIC gain control mode";
    mode.type = SoapySDR::ArgInfo::STRING;
    // Ask the daemon so the value matches the part even after a restart.
    mode.value = "slow_attack";
    try
    {
        mode.value = control_->gainMode(protoDirection(direction), channel);
    }
    catch (const std::exception &)
    {
    }
    mode.options.push_back("manual");
    mode.options.push_back("slow_attack");
    mode.options.push_back("fast_attack");
    settings.push_back(mode);

    // A module newer than its daemon should still enumerate: if the hardware
    // call is unimplemented, expose only the original gain mode.
    HardwareState hardware;
    bool haveHardware = true;
    try
    {
        hardware = control_->hardware();
    }
    catch (const std::exception &)
    {
        haveHardware = false;
    }
    if (haveHardware)
    {
        settings.push_back(boolArg("rfdc_tracking", "RF DC tracking",
                                   "Enable the RF DC offset tracking loop",
                                   hardware.rfdcTracking));
        settings.push_back(boolArg("bbdc_tracking", "Baseband DC tracking",
                                   "Enable the baseband DC offset tracking loop",
                                   hardware.bbdcTracking));
        settings.push_back(boolArg("quadrature_tracking", "Quadrature tracking",
                                   "Enable the RX quadrature (IQ) tracking loop",
                                   hardware.quadratureTracking));
        settings.push_back(boolArg("tx_auto_cal", "TX auto calibration",
                                   "Enable the TX automatic calibration",
                                   hardware.txAutoCal));
        SoapySDR::ArgInfo governor;
        governor.key = "rate_governor";
        governor.name = "Rate governor";
        governor.description = "Output sample rate governor";
        governor.type = SoapySDR::ArgInfo::STRING;
        governor.value = hardware.rateGovernor;
        governor.options.push_back("nominal");
        governor.options.push_back("highest");
        settings.push_back(governor);
    }
    return settings;
}

void SoapyPlutoSky::writeSetting(const int direction, const size_t channel, const std::string &key,
                                 const std::string &value)
{
    if (key == "gain_mode")
    {
        control_->setGainMode(protoDirection(direction), channel, value);
        return;
    }
    if (key == "rfdc_tracking" || key == "bbdc_tracking" || key == "quadrature_tracking"
        || key == "tx_auto_cal" || key == "rate_governor")
    {
        HardwareState hardware = control_->hardware();
        if (key == "rfdc_tracking") hardware.rfdcTracking = boolSetting(value, "rfdc_tracking");
        else if (key == "bbdc_tracking") hardware.bbdcTracking = boolSetting(value, "bbdc_tracking");
        else if (key == "quadrature_tracking")
            hardware.quadratureTracking = boolSetting(value, "quadrature_tracking");
        else if (key == "tx_auto_cal") hardware.txAutoCal = boolSetting(value, "tx_auto_cal");
        else
        {
            if (value != "nominal" && value != "highest")
                throw std::runtime_error("plutosky: unknown rate governor " + value);
            hardware.rateGovernor = value;
        }
        control_->setHardware(hardware);
        return;
    }
    if (!isStreamArgument(key)) return;
    if (key == "wire")
    {
        WireFormat parsed;
        if (!wireFormatFromName(value, parsed))
            throw std::runtime_error("plutosky: unknown wire format " + value);
    }
    if (key == "duplex_tx_rate_limit_sps" || key == "tx_only_rate_limit_sps" || key == "mtu"
        || key == "rx_queue")
    {
        char *end = nullptr;
        const double parsed = std::strtod(value.c_str(), &end);
        const bool valid =
            end != value.c_str() && *end == '\0' && std::isfinite(parsed) && parsed >= 1.0;
        if (!valid)
        {
            // Some clients write 0 for a numeric stream argument they have no value
            // for. That means "unset", not a one-sample-per-second limit.
            std::lock_guard<std::mutex> lock(streamSettingsMutex_);
            const auto byDirection = streamSettings_.find(direction);
            if (byDirection != streamSettings_.end()) byDirection->second.erase(key);
            return;
        }
    }
    std::lock_guard<std::mutex> lock(streamSettingsMutex_);
    streamSettings_[direction][key] = value;
}

std::string SoapyPlutoSky::readSetting(const int direction, const size_t channel,
                                       const std::string &key) const
{
    if (key == "gain_mode")
    {
        try
        {
            return control_->gainMode(protoDirection(direction), channel);
        }
        catch (const std::exception &)
        {
            return "manual";
        }
    }
    if (key == "rfdc_tracking" || key == "bbdc_tracking" || key == "quadrature_tracking"
        || key == "tx_auto_cal" || key == "rate_governor")
    {
        HardwareState hardware;
        try
        {
            hardware = control_->hardware();
        }
        catch (const std::exception &)
        {
            return std::string();
        }
        if (key == "rfdc_tracking") return hardware.rfdcTracking ? "true" : "false";
        if (key == "bbdc_tracking") return hardware.bbdcTracking ? "true" : "false";
        if (key == "quadrature_tracking") return hardware.quadratureTracking ? "true" : "false";
        if (key == "tx_auto_cal") return hardware.txAutoCal ? "true" : "false";
        if (key == "rate_governor") return hardware.rateGovernor;
        return std::string();
    }
    if (!isStreamArgument(key)) return std::string();
    std::lock_guard<std::mutex> lock(streamSettingsMutex_);
    const auto byDir = streamSettings_.find(direction);
    if (byDir == streamSettings_.end()) return std::string();
    const auto entry = byDir->second.find(key);
    return entry == byDir->second.end() ? std::string() : entry->second;
}

}  // namespace PlutoSky
