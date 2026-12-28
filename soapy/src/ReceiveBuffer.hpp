#pragma once

#include <cstdio>
#include <string>

namespace PlutoSky {

/// The warning for a data socket that got less buffer than it asked for, empty if it
/// got all of it. reportedBytes is what SO_RCVBUF reads back, which on Linux is
/// twice the size that was set.
inline std::string receiveBufferWarning(int wantedBytes, int reportedBytes)
{
#ifdef __linux__
    const int grantedBytes = reportedBytes / 2;
#else
    const int grantedBytes = reportedBytes;
#endif
    if (grantedBytes >= wantedBytes) return std::string();
    char text[320];
    std::snprintf(text, sizeof(text),
                  "plutosky: the system allows a network receive buffer of %.1f MB instead of "
                  "%.0f MB, so samples can be lost at high rates. On Linux, "
                  "\"sudo sysctl -w net.core.rmem_max=%d\" allows more",
                  grantedBytes / 1048576.0, wantedBytes / 1048576.0, wantedBytes);
    return text;
}

}  // namespace PlutoSky
