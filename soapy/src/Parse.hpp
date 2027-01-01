// Strict parsing for numeric device arguments and probe-tool options.

#pragma once

#include <cerrno>
#include <cmath>
#include <cstdlib>
#include <locale>
#include <sstream>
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

// Parses a whole finite floating-point number with a decimal point, whatever the
// program's locale has there. Throws std::runtime_error.
inline double parseFiniteDouble(const std::string &text, const char *what)
{
    if (text.empty() || text.find_first_of(" \t\r\n") != std::string::npos)
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    std::istringstream stream(text);
    stream.imbue(std::locale::classic());
    double value = 0.0;
    stream >> value;
    if (stream.fail() || stream.peek() != std::istringstream::traits_type::eof()
        || !std::isfinite(value))
        throw std::runtime_error(std::string("invalid ") + what + " \"" + text + "\"");
    return value;
}

}  // namespace PlutoSky
