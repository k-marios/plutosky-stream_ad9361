#include "Check.hpp"
#include "ReceiveBuffer.hpp"

using namespace PlutoSky;

int main()
{
    const int wanted = 16 * 1024 * 1024;
#ifdef __linux__
    const int factor = 2;
#else
    const int factor = 1;
#endif
    CHECK_STR(receiveBufferWarning(wanted, factor * wanted), "");
    CHECK(!receiveBufferWarning(wanted, factor * wanted - factor).empty());

    // What many distributions allow.
    const std::string text = receiveBufferWarning(wanted, factor * 212992);
    CHECK(text.find("of 0.2 MB instead of 16 MB") != std::string::npos);
    CHECK(text.find("sudo sysctl -w net.core.rmem_max=16777216\"") != std::string::npos);

    return PlutoSkyTest::summarize("test_receive_buffer");
}
