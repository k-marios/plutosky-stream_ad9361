// The tuning and bandwidth ranges the module advertises come from the
// daemon's capabilities, so an AD9361 board reports 70 MHz-6 GHz and 56 MHz
// instead of the AD9363 constants. A daemon too old to report them keeps the
// limits the module used before.

#include "Check.hpp"
#include "Control.hpp"

using namespace PlutoSky;

static BoardInfo infoFor(const char *chip, double minFrequency, double maxFrequency,
                         double minBandwidth, double maxBandwidth)
{
    BoardInfo info;
    info.chip = chip;
    info.minFrequency = minFrequency;
    info.maxFrequency = maxFrequency;
    info.minBandwidth = minBandwidth;
    info.maxBandwidth = maxBandwidth;
    return info;
}

int main()
{
    const BoardRanges ad9361 = boardRanges(
        infoFor("ad9361", 70e6, 6e9, 200e3, 56e6));
    CHECK_EQ(static_cast<long long>(ad9361.minFrequencyHz), 70000000LL);
    CHECK_EQ(static_cast<long long>(ad9361.maxFrequencyHz), 6000000000LL);
    CHECK_EQ(static_cast<long long>(ad9361.minBandwidthHz), 200000LL);
    CHECK_EQ(static_cast<long long>(ad9361.maxBandwidthHz), 56000000LL);

    const BoardRanges ad9363 = boardRanges(
        infoFor("ad9363", 325e6, 3.8e9, 200e3, 20e6));
    CHECK_EQ(static_cast<long long>(ad9363.minFrequencyHz), 325000000LL);
    CHECK_EQ(static_cast<long long>(ad9363.maxFrequencyHz), 3800000000LL);
    CHECK_EQ(static_cast<long long>(ad9363.maxBandwidthHz), 20000000LL);

    // A pre-capability daemon reports zeroes everywhere.
    const BoardRanges legacy = boardRanges(BoardInfo{});
    CHECK_EQ(static_cast<long long>(legacy.minFrequencyHz), 70000000LL);
    CHECK_EQ(static_cast<long long>(legacy.maxFrequencyHz), 6000000000LL);
    CHECK_EQ(static_cast<long long>(legacy.minBandwidthHz), 200000LL);
    CHECK_EQ(static_cast<long long>(legacy.maxBandwidthHz), 20000000LL);

    // One missing field falls back without disturbing the others.
    BoardInfo partial;
    partial.maxBandwidth = 56e6;
    const BoardRanges mixed = boardRanges(partial);
    CHECK_EQ(static_cast<long long>(mixed.maxBandwidthHz), 56000000LL);
    CHECK_EQ(static_cast<long long>(mixed.maxFrequencyHz), 6000000000LL);

    return PlutoSkyTest::summarize("test_ranges");
}
