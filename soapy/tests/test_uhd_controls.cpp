#include "Check.hpp"
#include "UhdControls.hpp"

using namespace PlutoSky;

static const double kMinHz = 70e6;
static const double kMaxHz = 6e9;

// A board whose LO ends up on a multiple of stepHz below what it is set to.
struct Lo
{
    double stepHz = 0.0;
    double hz = 0.0;
    int moves = 0;

    void set(const double askedHz)
    {
        hz = stepHz > 0.0 ? std::floor(askedHz / stepHz) * stepHz : askedHz;
        moves++;
    }
};

static void setDsp(const double offset, Lo &lo, UhdDspFrequency &dsp)
{
    const double from = lo.hz;
    const double to = dsp.target(from, offset, kMinHz, kMaxHz);
    if (!dsp.moves(from, to)) return;
    lo.set(to);
    dsp.moved(from, lo.hz, to);
}

// What UHD does for one tuning: it sets the LO, reads where that ended up, and asks
// the digital frequency for the rest. Returns the frequency it then works out.
static double tune(const double direction, const double targetHz, const double loOffsetHz, Lo &lo,
                   UhdDspFrequency &dsp)
{
    const double asked = std::min(kMaxHz, std::max(kMinHz, targetHz + loOffsetHz));
    lo.set(asked);
    dsp.reset(asked);
    setDsp(direction * (dsp.nominalLo(lo.hz) - targetHz), lo, dsp);
    return dsp.nominalLo(lo.hz) - direction * dsp.offset();
}

static void testTuningEndsWhereTheProgramAsked()
{
    for (const double direction : {1.0, -1.0})
    {
        for (const double offset : {0.0, 2e6, -2e6, 0.25})
        {
            UhdDspFrequency dsp(direction);
            Lo lo;
            const double got = tune(direction, 1e9, offset, lo, dsp);
            CHECK_NEAR(got, 1e9, 0.5);
            // Whatever UHD works out is where the LO is.
            CHECK_NEAR(got, lo.hz, 1e-3);
        }
        // Beyond the range the LO stops at its end, and UHD knows.
        UhdDspFrequency dsp(direction);
        Lo lo;
        CHECK_NEAR(tune(direction, 50e6, 0.0, lo, dsp), kMinHz, 1e-3);
        CHECK_NEAR(tune(direction, 50e6, 30e6, lo, dsp), kMinHz, 1e-3);
        CHECK_NEAR(lo.hz, kMinHz, 1e-3);
    }
}

static void testTheLoIsSetOnceForEachFrequency()
{
    for (const double direction : {1.0, -1.0})
    {
        UhdDspFrequency dsp(direction);
        Lo lo;
        lo.stepHz = 7.0;
        for (const double target : {2437e6, 868.3e6, 1842.5e6})
        {
            lo.moves = 0;
            CHECK_NEAR(tune(direction, target, 0.0, lo, dsp), lo.hz, 1e-3);
            CHECK(lo.moves == 1);
            CHECK_NEAR(lo.hz, target, 7.0);
            // With an offset, UHD itself sets it twice.
            lo.moves = 0;
            CHECK_NEAR(tune(direction, target, 2e6, lo, dsp), lo.hz, 1e-3);
            CHECK(lo.moves == 2);
            CHECK_NEAR(lo.hz, target, 7.0);
        }
        // The other channel of the direction moves the same LO.
        tune(direction, 1e9, 0.0, lo, dsp);
        lo.set(2e9);
        lo.moves = 0;
        setDsp(direction * 1e9, lo, dsp);
        CHECK(lo.moves == 1);
        CHECK_NEAR(lo.hz, 1e9, 7.0);
    }
}

static void testASecondOffsetReplacesTheFirst()
{
    UhdDspFrequency dsp(1.0);
    Lo lo;
    lo.set(1e9);
    dsp.reset(1e9);
    for (const double offset : {1e6, 3e6, 0.0})
    {
        lo.moves = 0;
        for (int i = 0; i < 2; i++) setDsp(offset, lo, dsp);
        CHECK(lo.moves == 1);
        CHECK_NEAR(lo.hz, 1e9 - offset, 1e-3);
        CHECK_NEAR(dsp.offset(), offset, 1e-3);
        CHECK_NEAR(dsp.nominalLo(lo.hz), 1e9, 1e-3);
    }
}

int main()
{
    testTuningEndsWhereTheProgramAsked();
    testTheLoIsSetOnceForEachFrequency();
    testASecondOffsetReplacesTheFirst();

    for (const char *name : {"RX1", "RX2", "TX/RX"}) CHECK(isUsrpAntenna(name));
    for (const char *name : {"", "A", "A_BALANCED", "RX3", "rx2"}) CHECK(!isUsrpAntenna(name));

    CHECK(!namesSeveralBoards({{"driver", "plutosky"}, {"addr", "192.168.200.10"}}));
    CHECK(namesSeveralBoards({{"addr0", "192.168.200.10"}, {"addr1", "192.168.200.11"}}));
    CHECK(namesSeveralBoards({{"serial0", "000a35000122"}}));

    // One name for each board, also when two have the same serial or none.
    for (const char *serial : {"000a35000122", ""})
    {
        const std::string name = uhdResource(serial, "192.168.200.10", "30000");
        CHECK(name == uhdResource(serial, "192.168.200.10", "30000"));
        CHECK(name != uhdResource(serial, "192.168.200.11", "30000"));
        CHECK(name != uhdResource(serial, "192.168.200.10", "30001"));
        CHECK(name != uhdResource("000a35000123", "192.168.200.10", "30000"));
    }

    return PlutoSkyTest::summarize("test_uhd_controls");
}
