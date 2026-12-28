#pragma once

#include <cmath>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>

namespace PlutoSky {

inline long long integerHz(double value, const char *name)
{
    if (!std::isfinite(value) || value < 0.0 ||
        value >= static_cast<double>(std::numeric_limits<long long>::max()))
    {
        throw std::invalid_argument(std::string("plutosky: ") + name +
                                    " must be a finite, non-negative number of Hz");
    }
    return std::llround(value);
}

// For the rates and bandwidths, which the control protocol holds in 32 bits.
inline uint32_t integerHz32(double value, const char *name)
{
    const long long hz = integerHz(value, name);
    if (hz > static_cast<long long>(std::numeric_limits<uint32_t>::max()))
    {
        throw std::invalid_argument(std::string("plutosky: ") + name + " is too high");
    }
    return static_cast<uint32_t>(hz);
}

}
