#include "Check.hpp"
#include "LeftoverFilter.hpp"

using namespace PlutoSky;

static const int64_t kMs = 1000000;
static const int64_t kStopped = 5000 * kMs;
static const int64_t kUntil = kStopped + 1000 * kMs;
// One tick per microsecond.
static const double kRateHz = 1e6;
static const uint64_t kAtOnce = 0;

// A run that has stopped, and the start of the next.
static LeftoverFilter restarted(uint64_t startTicks, uint64_t boardTicks)
{
    LeftoverFilter filter;
    CHECK(!filter.isLeftover(500000, kStopped - 2));
    CHECK(!filter.isLeftover(600000, kStopped - 1));
    filter.end(kUntil);
    filter.begin(startTicks, boardTicks, kStopped, kRateHz);
    return filter;
}

int main()
{
    LeftoverFilter first;
    first.begin(kAtOnce, 1000000, kStopped, kRateHz);
    CHECK(!first.isLeftover(700000, kStopped));

    // Three packets of the last run, then the first of this one.
    LeftoverFilter filter = restarted(kAtOnce, 1000000);
    CHECK(filter.isLeftover(700000, kStopped));
    CHECK(filter.isLeftover(800000, kStopped));
    CHECK(filter.isLeftover(999999, kStopped + 1));
    CHECK(!filter.isLeftover(1000000, kStopped + 2));
    CHECK(!filter.isLeftover(1100000, kStopped + 3));
    // Another client sets the clock back during the run.
    CHECK(!filter.isLeftover(5, kStopped + 4));
    CHECK(!filter.isLeftover(700000, kStopped + 5));

    // The clock was set back during the last run, and packets from before and
    // after that are left over.
    filter = restarted(kAtOnce, 5000);
    CHECK(filter.isLeftover(700000, kStopped));
    CHECK(filter.isLeftover(100, kStopped));
    CHECK(filter.isLeftover(4999, kStopped));
    CHECK(!filter.isLeftover(5000, kStopped));

    // Too long after the stop to be of the last run.
    filter = restarted(kAtOnce, 1000000);
    CHECK(filter.isLeftover(700000, kUntil - 1));
    CHECK(!filter.isLeftover(800000, kUntil));
    CHECK(!filter.isLeftover(900000, kUntil + 1));

    filter = restarted(kAtOnce, 1000000);
    filter.forget();
    CHECK(!filter.isLeftover(700000, kStopped));

    // The clock was set back between the runs. No packet of the new run can be
    // stamped later than the clock is, which goes on from the reading.
    filter = restarted(kAtOnce, 0);
    CHECK(filter.isLeftover(700000, kStopped + 10 * kMs));
    CHECK(filter.isLeftover(701000, kStopped + 10 * kMs));
    CHECK(!filter.isLeftover(9000, kStopped + 10 * kMs));
    CHECK(!filter.isLeftover(702000, kStopped + 11 * kMs));
    filter = restarted(kAtOnce, 0);
    CHECK(!filter.isLeftover(700000, kStopped + 700 * kMs));

    // A start at a set time. One that has passed starts the run at once.
    filter = restarted(650000, 1000000);
    CHECK(filter.isLeftover(700000, kStopped));
    CHECK(filter.isLeftover(999999, kStopped));
    CHECK(!filter.isLeftover(1000000, kStopped));
    filter = restarted(1050000, 1000000);
    CHECK(filter.isLeftover(700000, kStopped));
    CHECK(filter.isLeftover(1049999, kStopped + 50 * kMs));
    CHECK(!filter.isLeftover(1050000, kStopped + 50 * kMs));

    return PlutoSkyTest::summarize("test_leftover_filter");
}
