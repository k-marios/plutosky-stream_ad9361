#include "Check.hpp"
#include "TxLateness.hpp"

using namespace PlutoSky;

namespace {

// Writes every 5 ms for a while, and returns after how many ms the burst is given
// up, or -1.
template <typename Write> int givenUpAfter(const int ms, const Write &write)
{
    TxLateness lateness;
    const auto start = TxLateness::Time{} + std::chrono::hours(1);
    for (int at = 0; at < ms; at += 5)
        if (write(lateness, start + std::chrono::milliseconds(at), at)) return at;
    return -1;
}

}

int main()
{
    // 11 packets in each write of 5 ms.
    const auto sent = [](const int at) { return static_cast<uint64_t>(at / 5 * 11); };

    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, false, 0, sent(at)); }) == -1);
    // Every write starts late.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, true, false, 0, sent(at)); }) == 1000);
    // One write in time shows that the program has caught up.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, at != 500, false, 0, sent(at)); }) == 1505);
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, at % 1000 != 0, true, 0, sent(at)); }) == -1);
    // The lead looks sufficient, but the board reports that the packets are late.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, true, sent(at), sent(at)); }) == 1000);
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, true, sent(at) / 9, sent(at)); }) == 1000);
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, at != 500, sent(at), sent(at)); }) == 1505);
    // Only single packets are late: one every 50 ms. The first ones do not count
    // for ever either.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, true, static_cast<uint64_t>(at / 50), sent(at)); }) == -1);
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, true, 1000u + static_cast<uint64_t>(at / 50), sent(at)); })
        == -1);
    // They stay single when a write now and then starts late as well.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, at % 500 == 0, true, static_cast<uint64_t>(at / 50), sent(at)); })
        == -1);
    // The counters start again when the stream does.
    CHECK(givenUpAfter(5000, [&](TxLateness &l, TxLateness::Time now, int at) {
        return l.lasts(now, false, true, at < 500 ? 1000u : 0u, sent(at)); }) == -1);

    TxLateness lateness;
    const auto start = TxLateness::Time{} + std::chrono::hours(1);
    CHECK(!lateness.lasts(start, true, true, 0, 0));
    lateness.reset();
    CHECK(!lateness.lasts(start + std::chrono::seconds(2), true, true, 100, 100));
    CHECK(lateness.lasts(start + std::chrono::seconds(3), true, true, 100, 100));
    return PlutoSkyTest::summarize("test_tx_lateness");
}
