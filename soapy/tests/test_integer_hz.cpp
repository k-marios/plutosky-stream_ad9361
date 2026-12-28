#include "Check.hpp"
#include "IntegerHz.hpp"
#include "Json.hpp"

#include <limits>
#include <stdexcept>

using namespace PlutoSky;

static bool rejects(double value)
{
    try { (void)integerHz(value, "frequency"); }
    catch (const std::invalid_argument &) { return true; }
    return false;
}

static bool rejects32(double value)
{
    try { (void)integerHz32(value, "sample rate"); }
    catch (const std::invalid_argument &) { return true; }
    return false;
}

int main()
{
    CHECK_EQ(integerHz(1852500000.0, "frequency"), 1852500000LL);
    CHECK_EQ(integerHz(1852500000.25, "frequency"), 1852500000LL);
    CHECK_EQ(integerHz(1852500000.75, "frequency"), 1852500001LL);
    CHECK_STR(Json(integerHz(1852500000.25, "frequency")).dump(), "1852500000");
    CHECK(rejects(-1.0));
    CHECK(rejects(std::numeric_limits<double>::infinity()));
    CHECK(rejects(std::numeric_limits<double>::quiet_NaN()));
    CHECK(rejects(static_cast<double>(std::numeric_limits<long long>::max())));

    CHECK_EQ(integerHz32(61440000.0, "sample rate"), 61440000u);
    CHECK_EQ(integerHz32(4294967295.0, "sample rate"), 4294967295u);
    CHECK(rejects32(4294967296.0));
    // 2^32 more than a rate the radio can do.
    CHECK(rejects32(4294967296.0 + 2000000.0));
    CHECK(rejects32(1e300));
    CHECK(rejects32(-2000000.0));
    CHECK(rejects32(std::numeric_limits<double>::infinity()));
    CHECK(rejects32(std::numeric_limits<double>::quiet_NaN()));
    return PlutoSkyTest::summarize("test_integer_hz");
}
