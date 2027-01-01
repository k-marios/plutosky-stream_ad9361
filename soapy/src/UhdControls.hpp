// What the module shows to programs written for UHD, which reach it through
// SoapyUHD, and not to SoapySDR ones. Kept free of SoapySDR so tests need no
// runtime.

#pragma once

#include "HardwareKey.hpp"

#include <algorithm>
#include <cmath>
#include <string>

namespace PlutoSky {

// SoapyUHD passes on named gain stages only, so the one gain of a channel gets a
// name, the one it has on a B200. SoapySDR programs would show it as a second
// slider for the same gain.
static const char *const kUhdGainElement = "PGA";
// SoapyUHD takes a second tunable component for the USRP's digital frequency.
// Without one it only stores what a program sets there.
static const char *const kUhdDspComponent = "BB";
// UHD tells its open devices apart by this key alone when a search returns it.
// Otherwise two blocks of one program whose arguments differ would open the
// board twice, and the second one's stream would be refused.
static const char *const kUhdResourceArg = "resource";

// The antenna names of the common USRPs. Programs set them without asking which
// ones the device has.
inline bool isUsrpAntenna(const std::string &name)
{
    return name == "TX/RX" || name == "RX2" || name == "RX1";
}

// UHD numbers the arguments when a program asks for several boards as one device.
inline bool namesSeveralBoards(const DeviceArgs &args)
{
    return args.count("addr0") != 0 || args.count("serial0") != 0
        || args.count("resource0") != 0;
}

// The address is part of it because boards can have the same serial.
inline std::string uhdResource(const std::string &serial, const std::string &addr,
                               const std::string &port)
{
    return "plutosky " + serial + " " + addr + ":" + port;
}

// The USRP's digital frequency, which UHD sets after the LO: it shifts what is
// received down by that much, and what is transmitted up. The board has none, so
// its LO moves instead, and the frequency that UHD works out is the real one.
class UhdDspFrequency {
public:
    // direction is +1 for receive and -1 for transmit.
    explicit UhdDspFrequency(const double direction = 1.0) : sign_(direction) {}

    // The frequency UHD takes for the LO's, given where the LO is.
    double nominalLo(const double loHz) const { return loHz + sign_ * offsetHz_; }
    double offset() const { return offsetHz_; }

    // Notes that the LO was set to a frequency, which begins a new tuning.
    void reset(const double askedHz)
    {
        offsetHz_ = 0.0;
        askedHz_ = askedHz;
    }

    // Whether the LO has to move for a new target, given where it is. It ends up a
    // few hertz beside what it is set to, and UHD then asks for the rest. Setting it
    // to the same frequency again would only interrupt the samples.
    bool moves(const double loHz, const double targetHz) const
    {
        const bool asAsked = std::fabs(loHz - askedHz_) < kLoErrorHz;
        return std::fabs(targetHz - (asAsked ? askedHz_ : loHz)) >= 1.0;
    }

    // Where the LO has to be for an offset, given where it is.
    double target(const double loHz, const double offsetHz, const double minHz,
                  const double maxHz) const
    {
        return std::min(maxHz, std::max(minHz, nominalLo(loHz) - sign_ * offsetHz));
    }

    // Notes the offset that a move of the LO comes to, and what it was set to.
    void moved(const double fromHz, const double toHz, const double askedHz)
    {
        offsetHz_ += sign_ * (fromHz - toHz);
        askedHz_ = askedHz;
    }

private:
    // More than the LO is ever beside what it was set to.
    static constexpr double kLoErrorHz = 10.0;

    double sign_;
    double offsetHz_ = 0.0;
    double askedHz_ = 0.0;
};

}  // namespace PlutoSky
