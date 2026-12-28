// Strict parsing for numeric device arguments and probe-tool options.

#pragma once

#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <stdexcept>
#include <string>

namespace PlutoSky {

// Parses a whole base-10 integer in [min, max]. Throws std::runtime_error.
inline long long parseInteger(const std::string &text, const char *what, long long min,
                              long long max)
{
    if (text.empty() || text.find_first_of(" \t\r\n") != std::string::npos)
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    errno = 0;
    char *end = nullptr;
    const long long value = std::strtoll(text.c_str(), &end, 10);
    if (errno == ERANGE || end == text.c_str() || *end != '\0' || value < min || value > max)
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    return value;
}

// Parses a whole finite floating-point number. Throws std::runtime_error.
inline double parseFiniteDouble(const std::string &text, const char *what)
{
    if (text.empty() || text.find_first_of(" \t\r\n") != std::string::npos)
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    errno = 0;
    char *end = nullptr;
    const double value = std::strtod(text.c_str(), &end);
    if (errno == ERANGE || end == text.c_str() || *end != '\0' || !std::isfinite(value))
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    return value;
}

}  // namespace PlutoSky
