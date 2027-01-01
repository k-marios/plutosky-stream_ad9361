#pragma once

#include "HardwareKey.hpp"

#include <string>

namespace PlutoSky {

// The arguments getStreamArgsInfo advertises. As device arguments they are the
// defaults for the streams.
inline bool isStreamArgument(const std::string &key)
{
    return key == "wire" || key == "mtu" || key == "rx_queue" || key == "cs16_scale"
        || key == "duplex_tx_rate_limit_sps" || key == "tx_only_rate_limit_sps";
}

// A program may search first and open what was found, without the arguments it
// searched with.
inline void keepStreamArgs(DeviceArgs &found, const DeviceArgs &args)
{
    for (const auto &arg : args)
        if (isStreamArgument(arg.first)) found[arg.first] = arg.second;
}

}  // namespace PlutoSky
