#include "Check.hpp"
#include "Parse.hpp"

#include <clocale>
#include <cstdio>

using namespace PlutoSky;

template <typename Call> static bool throws(const Call &call)
{
    try { call(); }
    catch (const std::runtime_error &) { return true; }
    return false;
}

static void testNumbers()
{
    CHECK_NEAR(parseFiniteDouble("30.72e6", "x"), 30.72e6, 1e-3);
    CHECK_NEAR(parseFiniteDouble("30720000", "x"), 30.72e6, 1e-3);
    CHECK_NEAR(parseFiniteDouble("-0.5", "x"), -0.5, 1e-12);
    CHECK_NEAR(parseFiniteDouble(".5", "x"), 0.5, 1e-12);
    for (const char *text : {"", " 1", "1 ", "1,5", "1.5.2", "1e", "1e999", "nan", "inf", "fast", "5M"})
        CHECK(throws([text] { parseFiniteDouble(text, "x"); }));

    CHECK(parseInteger("65535", "x", 1, 65535) == 65535);
    for (const char *text : {"", "0", "65536", "1.5", "0x10", "x"})
        CHECK(throws([text] { parseInteger(text, "x", 1, 65535); }));
}

int main()
{
    testNumbers();
    // Programs with a Qt window take over the user's locale, and many of those have
    // a decimal comma.
    bool tried = false;
    for (const char *name : {"de_DE.UTF-8", "el_GR.UTF-8", "fr_FR.UTF-8"})
    {
        if (std::setlocale(LC_ALL, name) == nullptr) continue;
        tried = true;
        CHECK(std::localeconv()->decimal_point[0] == ',');
        testNumbers();
    }
    if (!tried) std::printf("test_parse: no locale with a decimal comma here, not tried\n");
    return PlutoSkyTest::summarize("test_parse");
}
