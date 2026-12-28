// Host buffer conversion: every wire format against CS16 and CF32, the native
// raw paths, and the two-channel interleave.

#include "Check.hpp"
#include "Convert.hpp"
#include "Vita.hpp"

#include <algorithm>
#include <limits>
#include <vector>

using namespace PlutoSky;

static std::vector<Sample> ramp(size_t count)
{
    std::vector<Sample> out(count);
    for (size_t n = 0; n < count; n++)
    {
        out[n].i = static_cast<int16_t>(kSampleMin + static_cast<int>(n * 37 % 4096));
        out[n].q = static_cast<int16_t>(kSampleMax - static_cast<int>(n * 53 % 4096));
    }
    return out;
}

static void testFormatPolicy()
{
    CHECK(hostFormatAllowed(WireFormat::Cs12, HostFormat::Cs12));
    CHECK(hostFormatAllowed(WireFormat::Cs12, HostFormat::Cs16));
    CHECK(hostFormatAllowed(WireFormat::Cs12, HostFormat::Cf32));
    CHECK(!hostFormatAllowed(WireFormat::Cs12, HostFormat::Cs8));
    CHECK(hostFormatAllowed(WireFormat::Cs8, HostFormat::Cs8));
    CHECK(!hostFormatAllowed(WireFormat::Cs8, HostFormat::Cs12));
    CHECK(hostFormatAllowed(WireFormat::Bfp8, HostFormat::Cs16));
    CHECK(hostFormatAllowed(WireFormat::Bfp8, HostFormat::Cf32));
    CHECK(!hostFormatAllowed(WireFormat::Bfp8, HostFormat::Cs12));

    CHECK(nativeHostFormat(WireFormat::Cs12) == HostFormat::Cs12);
    CHECK(nativeHostFormat(WireFormat::Cs8) == HostFormat::Cs8);
    CHECK(nativeHostFormat(WireFormat::Bfp8) == HostFormat::Cs16);
}

// A CS12 round trip is exact, so the host buffer must come back unchanged.
static void testCs12RoundTrip()
{
    const std::vector<Sample> samples = ramp(64);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, samples.size()));
    packSamples(WireFormat::Cs12, samples.data(), samples.size(), payload.data());

    std::vector<int16_t> host(samples.size() * 2);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cs16, payload.data(), 0, samples.size(), 1, buffs,
                  0, staging.data());
    for (size_t n = 0; n < samples.size(); n++)
    {
        CHECK_EQ(host[n * 2 + 0], samples[n].i);
        CHECK_EQ(host[n * 2 + 1], samples[n].q);
    }

    std::vector<uint8_t> again(payload.size());
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs16, inputs, 0, samples.size(), 1, again.data(), 0,
                  staging.data());
    CHECK(again == payload);
}

// The full-scale CS16 that UHD applications use holds the 12-bit value in
// the top bits and rounds the low bits away on transmit.
static void testCs16MsbScale()
{
    const std::vector<Sample> samples = ramp(64);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, samples.size()));
    packSamples(WireFormat::Cs12, samples.data(), samples.size(), payload.data());

    std::vector<int16_t> host(samples.size() * 2);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cs16Msb, payload.data(), 0, samples.size(), 1,
                  buffs, 0, staging.data());
    for (size_t n = 0; n < samples.size(); n++)
    {
        CHECK_EQ(host[n * 2 + 0], samples[n].i * 16);
        CHECK_EQ(host[n * 2 + 1], samples[n].q * 16);
    }

    std::vector<uint8_t> again(payload.size());
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs16Msb, inputs, 0, samples.size(), 1,
                  again.data(), 0, staging.data());
    CHECK(again == payload);

    const int16_t extremes[4] = {32767, -32768, 7, 8};
    const void *extremeInputs[1] = {extremes};
    std::vector<Sample> decoded(2);
    std::vector<uint8_t> packed(payloadBytesFor(WireFormat::Cs12, decoded.size()));
    hostToPayload(WireFormat::Cs12, HostFormat::Cs16Msb, extremeInputs, 0, decoded.size(), 1,
                  packed.data(), 0, staging.data());
    unpackSamples(WireFormat::Cs12, packed.data(), 0, decoded.size(), decoded.data());
    CHECK_EQ(decoded[0].i, kSampleMax);
    CHECK_EQ(decoded[0].q, kSampleMin);
    CHECK_EQ(decoded[1].i, 0);
    CHECK_EQ(decoded[1].q, 1);

    HostFormat format = HostFormat::Cs16;
    CHECK(cs16FormatFromScale("16", format));
    CHECK(format == HostFormat::Cs16Msb);
    CHECK(cs16FormatFromScale("12", format));
    CHECK(format == HostFormat::Cs16);
    CHECK(!cs16FormatFromScale("14", format));
    CHECK(hostFormatAllowed(WireFormat::Bfp8, HostFormat::Cs16Msb));
}

static void testCf32RoundTrip()
{
    const std::vector<Sample> samples = ramp(32);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, samples.size()));
    packSamples(WireFormat::Cs12, samples.data(), samples.size(), payload.data());

    std::vector<float> host(samples.size() * 2);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cf32, payload.data(), 0, samples.size(), 1, buffs,
                  0, staging.data());
    for (size_t n = 0; n < samples.size(); n++)
    {
        CHECK_NEAR(host[n * 2 + 0], samples[n].i / kSampleFullScale, 1e-6);
        CHECK_NEAR(host[n * 2 + 1], samples[n].q / kSampleFullScale, 1e-6);
    }

    std::vector<uint8_t> again(payload.size());
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cf32, inputs, 0, samples.size(), 1, again.data(), 0,
                  staging.data());
    CHECK(again == payload);
}

static void testRawNativePath()
{
    const std::vector<Sample> samples = ramp(48);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, samples.size()));
    packSamples(WireFormat::Cs12, samples.data(), samples.size(), payload.data());

    std::vector<uint8_t> host(samples.size() * kCs12SampleBytes);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cs12, payload.data(), 0, samples.size(), 1, buffs,
                  0, staging.data());
    // Only the byte order differs: the host has the samples little-endian.
    for (size_t n = 0; n < samples.size(); n++)
    {
        const uint32_t word = static_cast<uint32_t>(host[n * 3 + 0])
                            | (static_cast<uint32_t>(host[n * 3 + 1]) << 8)
                            | (static_cast<uint32_t>(host[n * 3 + 2]) << 16);
        CHECK_EQ(word & 0xFFF, static_cast<uint32_t>(samples[n].i) & 0xFFF);
        CHECK_EQ(word >> 12, static_cast<uint32_t>(samples[n].q) & 0xFFF);
    }
    std::vector<uint8_t> returned(payload.size());
    const void *hostInputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs12, hostInputs, 0, samples.size(), 1,
                  returned.data(), 0, staging.data());
    CHECK(returned == payload);

    // The path that decodes each sample must agree with the raw copy.
    std::vector<int16_t> viaCs16(samples.size() * 2);
    void *wide[1] = {viaCs16.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cs16, payload.data(), 0, samples.size(), 1, wide, 0,
                  staging.data());
    std::vector<uint8_t> repacked(payload.size());
    const void *inputs[1] = {viaCs16.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs16, inputs, 0, samples.size(), 1, repacked.data(),
                  0, staging.data());
    CHECK(repacked == payload);
    std::vector<Sample> padded(samples.size() + 1);
    std::vector<uint8_t> withPad(payloadBytesFor(WireFormat::Cs12, samples.size() + 1));
    hostToPayload(WireFormat::Cs12, HostFormat::Cs12, hostInputs, 0, samples.size(), 1,
                  withPad.data(), 1, padded.data());
    CHECK(std::vector<uint8_t>(withPad.begin(), withPad.begin() + payload.size()) == payload);
}

// CS12 as programs expect it in memory, with I = 0x123 and Q = 0x456 for one
// channel and I = -2 and Q = 0x7FF for the other.
static void testCs12HostBytes()
{
    const uint8_t wire[6] = {0x12, 0x34, 0x56, 0xFF, 0xE7, 0xFF};
    const uint8_t first[3] = {0x23, 0x61, 0x45};
    const uint8_t second[3] = {0xFE, 0xFF, 0x7F};
    uint8_t host[2][3];
    void *buffs[2] = {host[0], host[1]};
    std::vector<Sample> staging(2);
    payloadToHost(WireFormat::Cs12, HostFormat::Cs12, wire, 0, 1, 2, buffs, 0, staging.data());
    CHECK(std::equal(first, first + 3, host[0]));
    CHECK(std::equal(second, second + 3, host[1]));

    uint8_t again[6];
    const void *inputs[2] = {host[0], host[1]};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs12, inputs, 0, 1, 2, again, 0, staging.data());
    CHECK(std::equal(wire, wire + 6, again));
}

static void testCs8Scaling()
{
    std::vector<Sample> samples(4);
    samples[0].i = 2047; samples[0].q = -2048;
    samples[1].i = 16; samples[1].q = -16;
    samples[2].i = 15; samples[2].q = -15;
    samples[3].i = 0; samples[3].q = 0;

    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs8, samples.size()));
    packSamples(WireFormat::Cs8, samples.data(), samples.size(), payload.data());
    CHECK_EQ(static_cast<int>(static_cast<int8_t>(payload[0])), 127);
    CHECK_EQ(static_cast<int>(static_cast<int8_t>(payload[1])), -128);

    // CS16 keeps the 12-bit scale, so a cs8 sample reads back shifted up by four.
    std::vector<int16_t> host(samples.size() * 2);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    payloadToHost(WireFormat::Cs8, HostFormat::Cs16, payload.data(), 0, samples.size(), 1, buffs, 0,
                  staging.data());
    CHECK_EQ(host[0], int16_t(2032));
    CHECK_EQ(host[1], int16_t(-2048));
    CHECK_EQ(host[2], int16_t(16));
    CHECK_EQ(host[3], int16_t(-16));
    CHECK_EQ(host[4], int16_t(0));
}

// CF32 values that are NaN, infinite or far outside the sample range clamp in
// floating point before the conversion to an integer.
static void testCf32OutOfRange()
{
    const float nan = std::numeric_limits<float>::quiet_NaN();
    const float inf = std::numeric_limits<float>::infinity();
    const float values[] = {nan, inf, -inf, 1e33f, -1e33f, 1.0f, -1.0f};
    const int16_t expectedI[] = {0, kSampleMax, kSampleMin, kSampleMax,
                                 kSampleMin, kSampleMax, kSampleMin};
    const int16_t expectedQ[] = {0, kSampleMin, kSampleMax, kSampleMin,
                                 kSampleMax, kSampleMin, kSampleMax};
    const size_t count = sizeof(values) / sizeof(values[0]);

    std::vector<float> host(count * 2);
    for (size_t n = 0; n < count; n++)
    {
        host[n * 2 + 0] = values[n];
        host[n * 2 + 1] = -values[n];
    }
    std::vector<Sample> staging(count);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, count));
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cf32, inputs, 0, count, 1, payload.data(), 0,
                  staging.data());
    std::vector<Sample> decoded(count);
    unpackSamples(WireFormat::Cs12, payload.data(), 0, count, decoded.data());
    for (size_t n = 0; n < count; n++)
    {
        CHECK_EQ(decoded[n].i, expectedI[n]);
        CHECK_EQ(decoded[n].q, expectedQ[n]);
    }
}

// Negative CS8 host samples are scaled without a left shift of a negative
// value, which is undefined in C++17.
static void testCs8NegativeHostSamples()
{
    const int8_t iValues[] = {-128, -1, -16, -127, 0, 127};
    const int8_t qValues[] = {127, -127, -16, -1, 0, -128};
    const size_t count = sizeof(iValues) / sizeof(iValues[0]);

    std::vector<int8_t> host(count * 2);
    for (size_t n = 0; n < count; n++)
    {
        host[n * 2 + 0] = iValues[n];
        host[n * 2 + 1] = qValues[n];
    }
    std::vector<Sample> staging(count);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, count));
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs8, inputs, 0, count, 1, payload.data(), 0,
                  staging.data());
    std::vector<Sample> decoded(count);
    unpackSamples(WireFormat::Cs12, payload.data(), 0, count, decoded.data());
    for (size_t n = 0; n < count; n++)
    {
        CHECK_EQ(decoded[n].i, static_cast<int16_t>(iValues[n] * 16));
        CHECK_EQ(decoded[n].q, static_cast<int16_t>(qValues[n] * 16));
    }
}

static void testTwoChannelInterleave()
{
    const size_t elems = 16;
    std::vector<int16_t> ch0(elems * 2), ch1(elems * 2);
    for (size_t n = 0; n < elems; n++)
    {
        ch0[n * 2 + 0] = static_cast<int16_t>(100 + n);
        ch0[n * 2 + 1] = static_cast<int16_t>(-(100 + static_cast<int>(n)));
        ch1[n * 2 + 0] = static_cast<int16_t>(-(900 + static_cast<int>(n)));
        ch1[n * 2 + 1] = static_cast<int16_t>(900 + n);
    }

    std::vector<Sample> staging(elems * 2 + kBfp8BlockSamples);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Cs12, elems * 2));
    const void *inputs[2] = {ch0.data(), ch1.data()};
    hostToPayload(WireFormat::Cs12, HostFormat::Cs16, inputs, 0, elems, 2, payload.data(), 0,
                  staging.data());

    // Channel 0 sample n sits immediately before channel 1 sample n.
    std::vector<Sample> onWire(elems * 2);
    unpackSamples(WireFormat::Cs12, payload.data(), 0, elems * 2, onWire.data());
    for (size_t n = 0; n < elems; n++)
    {
        CHECK_EQ(onWire[n * 2 + 0].i, ch0[n * 2 + 0]);
        CHECK_EQ(onWire[n * 2 + 1].i, ch1[n * 2 + 0]);
    }

    std::vector<int16_t> back0(elems * 2, 0), back1(elems * 2, 0);
    void *outputs[2] = {back0.data(), back1.data()};
    payloadToHost(WireFormat::Cs12, HostFormat::Cs16, payload.data(), 0, elems, 2, outputs, 0,
                  staging.data());
    CHECK(back0 == ch0);
    CHECK(back1 == ch1);
}

// A partial read leaves the rest of the packet for the next call.
static void testPartialConsumption()
{
    const std::vector<Sample> samples = ramp(32);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Bfp8, samples.size()));
    packSamples(WireFormat::Bfp8, samples.data(), samples.size(), payload.data());

    std::vector<Sample> reference(samples.size());
    unpackSamples(WireFormat::Bfp8, payload.data(), 0, samples.size(), reference.data());

    std::vector<int16_t> host(samples.size() * 2, 0);
    std::vector<Sample> staging(samples.size());
    void *buffs[1] = {host.data()};
    const size_t firstChunk = 21;
    payloadToHost(WireFormat::Bfp8, HostFormat::Cs16, payload.data(), 0, firstChunk, 1, buffs, 0,
                  staging.data());
    payloadToHost(WireFormat::Bfp8, HostFormat::Cs16, payload.data(), firstChunk,
                  samples.size() - firstChunk, 1, buffs, firstChunk, staging.data());
    for (size_t n = 0; n < samples.size(); n++)
    {
        CHECK_EQ(host[n * 2 + 0], reference[n].i);
        CHECK_EQ(host[n * 2 + 1], reference[n].q);
    }
}

// A transmit tail shorter than a block is padded with zeros at the block exponent.
static void testBfpTailPadding()
{
    const size_t elems = 20;
    std::vector<int16_t> host(elems * 2);
    for (size_t n = 0; n < elems * 2; n++) host[n] = static_cast<int16_t>(n + 1);

    const size_t pad = kBfp8BlockSamples - (elems % kBfp8BlockSamples);
    std::vector<Sample> staging(elems + pad);
    std::vector<uint8_t> payload(payloadBytesFor(WireFormat::Bfp8, elems + pad));
    const void *inputs[1] = {host.data()};
    hostToPayload(WireFormat::Bfp8, HostFormat::Cs16, inputs, 0, elems, 1, payload.data(), pad,
                  staging.data());

    std::vector<Sample> decoded(elems + pad);
    unpackSamples(WireFormat::Bfp8, payload.data(), 0, elems + pad, decoded.data());
    for (size_t n = elems; n < elems + pad; n++)
    {
        CHECK_EQ(decoded[n].i, int16_t(0));
        CHECK_EQ(decoded[n].q, int16_t(0));
    }
    CHECK_EQ(payload.size(), size_t(2 * kBfp8BlockBytes));
}

static void testFullScale()
{
    // The highest value that each format can hold for a 12-bit sample.
    CHECK_EQ(hostFullScale(HostFormat::Cs12), 2047.0);
    CHECK_EQ(hostFullScale(HostFormat::Cs16), 2047.0);
    CHECK_EQ(hostFullScale(HostFormat::Cs16Msb), 32752.0);
    CHECK_EQ(hostFullScale(HostFormat::Cs8), 127.0);
    CHECK_EQ(hostFullScale(HostFormat::Cf32), 1.0);
}

int main()
{
    testFullScale();
    testFormatPolicy();
    testCs12RoundTrip();
    testCs16MsbScale();
    testCf32RoundTrip();
    testRawNativePath();
    testCs12HostBytes();
    testCs8Scaling();
    testCf32OutOfRange();
    testCs8NegativeHostSamples();
    testTwoChannelInterleave();
    testPartialConsumption();
    testBfpTailPadding();
    return PlutoSkyTest::summarize("test_convert");
}
