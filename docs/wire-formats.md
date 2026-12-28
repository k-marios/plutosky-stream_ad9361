# Wire formats

The board and the host exchange samples as VITA 49.2 signal data packets, one per
UDP/IPv4 datagram. All fields are big-endian. A client opens a stream over gRPC first, as
[control-protocol.md](control-protocol.md#streams) describes.

[`tools/vita.py`](../tools/vita.py) is a reference implementation in Python, and
[`tools/vectors/wire_formats.json`](../tools/vectors/wire_formats.json) has test vectors.

## Packet layout

| Word | Field | Value |
|---|---|---|
| 0 | Header | Packet type 0001 (data with stream id), C=1, T=1 on end of burst and 0 otherwise, TSI=00, TSF=01, packet count, packet size |
| 1 | Stream id | Assigned by the daemon in `OpenStream` |
| 2 | Class id, OUI | 0 |
| 3 | Class id, codes | Information class 0x0001 in the high half, packet class in the low half |
| 4 | Timestamp, high word | Time of the first sample in the payload, in ticks of the board's clock |
| 5 | Timestamp, low word | |
| 6.. | Payload | Samples in the stream's format, zero-padded to a whole word; empty only on a trailer-only end-of-burst packet |
| last | Trailer | End-of-burst packets only: bit 0 set, all others 0 |

Header word 0 fields:

| Bits | Field |
|---|---|
| 31:28 | Packet type, 0001 |
| 27 | C, class id present, always 1 |
| 26 | T, trailer present |
| 25:24 | 0 |
| 23:22 | TSI, 00 (no integer timestamp) |
| 21:20 | TSF, 01 (sample count) |
| 19:16 | Packet count, incremented per stream modulo 16 |
| 15:0 | Packet size in 32-bit words, header and trailer included |

The timestamp is the board timebase: a 64-bit count at the `tick_rate_hz` that
`GetSampleRate` reports. Consecutive samples of a stream are
`rx_ticks_per_sample` or `tx_ticks_per_sample` counts apart. `SetHardwareTime`
sets the timebase.

## Formats

| Packet class | Format | Bytes |
|---|---|---|
| 0x0001 | cs12 | 3 per sample |
| 0x0002 | cs8 | 2 per sample |
| 0x0003 | bfp8 | 33 per block of 16 samples |

### cs12

Two 12-bit two's-complement values per sample, I then Q, most significant bit
first, with no padding between samples. Each sample occupies three bytes:

| Byte | Bits |
|---|---|
| 0 | I[11:4] |
| 1 | I[3:0], Q[11:8] |
| 2 | Q[7:0] |

### cs8

One signed byte for I and one for Q: the top 8 bits of each 12-bit value. On
transmit each byte is shifted left by 4.

### bfp8

Blocks of 16 samples in 33 bytes:

| Bytes | Content |
|---|---|
| 0..31 | 16 pairs of signed 8-bit mantissas, I then Q |
| 32 | Exponent in bits 3:0, bits 7:4 zero |

The exponent is `e = max(0, msb(max|x|) - 6)`, where `max|x|` is the largest
magnitude of the 32 components of the block and `msb` is the index of its
highest set bit. Each mantissa is
`x / 2^e` rounded half away from zero and clamped to [-128, 127]. The decoded
value is `mantissa * 2^e`, saturated to the 12-bit range. `e` is 0 to 4, or 5
for a block that holds -2048.

## Packet size

A full packet holds the largest sample count whose padded payload fits the MTU
less 56 bytes: 20 for IPv4, 8 for UDP, 24 for the VITA header and 4 for the
trailer. The trailer allowance is reserved in every packet, so a full packet
that ends a burst still fits. For bfp8 the count is a whole number of blocks.

With an MTU of 1500 and one channel, a full packet has:

| Format | Samples | Payload |
|---|---|---|
| cs12 | 481 | 1443 bytes, padded to 1444 |
| cs8 | 722 | 1444 bytes |
| bfp8 | 688 (43 blocks) | 1419 bytes, padded to 1420 |

The receiver takes a packet's sample count as the largest count that fits its
padded payload. A short packet therefore must not hold a cs12 count of 3
modulo 4 or an odd cs8 count, which pad to one sample more.

## Two channels

A two-channel stream interleaves the channels by sample: channel 0 sample n,
channel 1 sample n, channel 0 sample n+1. The number of samples in a packet is
rounded down to an even number, so that it holds whole sample periods: 480
samples (240 per channel) for cs12. In bfp8 a block holds 8 samples of each
channel under one exponent. The timestamp is the time of the first sample
period, the same for both channels.

`OpenStream` returns the number of samples in a full packet, both channels
together, as `samples_per_packet`. Both ends use it.

## Receive

Every receive packet is full and has no trailer. The next packet has the timestamp of the
last one plus its samples per channel times `rx_ticks_per_sample`. A higher timestamp means
that samples are missing. Check the timestamp and not only the packet count: when the board
had no room for the samples, the packet count has no gap, and `overflow` in `StatusTick`
counts them.

`SetHardwareTime` makes the timestamps of a running stream jump. The last packet before a
stop can end with zeros instead of samples. The UDP checksum is 0, which means that there is
none.

## Transmit

The host sends packets in the same layout, from the address and port that sent the first
empty packet ([control-protocol.md](control-protocol.md#streams)).

### When packets play

- A packet plays when the timebase reaches its timestamp, and each later sample
  `tx_ticks_per_sample` counts after the one before. The packet that continues a burst has
  the timestamp of the last packet plus its samples per channel times
  `tx_ticks_per_sample`.
- A packet must reach the board about 1 ms before its timestamp. 2 to 3 ms are safer. One
  whose timestamp has passed is dropped and counted as late.
- Without an end-of-burst packet, the next packet continues the burst, and a gap in
  timestamps plays as zeros.

### How many packets to send

- The host keeps at most `window` packets outstanding; `OpenStream` returns that number. A
  packet is done when `consumed` in `StatusTick` is at least the packet's timestamp plus its
  sample count over all channels. Do not multiply that count by `tx_ticks_per_sample`. Late
  packets count as done too.
- Spread the packets over time, at about the sample rate. While the board also sends
  receive samples, it drops packets that arrive back to back. Such a loss shows in the
  counter `gaps`.

### Ending a burst

- An end-of-burst packet sets T and ends with the trailer. It holds the last samples of the
  burst or none.
- Stamp a packet without samples with the tick after the burst's last sample, the timestamp
  that the next data packet would have had. At or before the last sample's tick it counts as
  late, although it still ends the burst. A later timestamp keeps the burst open until then,
  playing zeros.
- A packet without samples takes up the sample period it is stamped with, so the next burst
  starts at least one sample after it. A packet stamped on the same tick is dropped as late.
- When `tx_ticks_per_sample` is above 1, start a burst right where the one before it ends or
  at least one sample later. Anything in between cuts the last sample of the earlier burst
  short.

### What the board drops

The board checks each packet and drops a wrong one without a word to the host. It must have:

- the source address and port of the first empty packet, no IP options and no fragments;
- the fixed header fields, the stream id and the packet class as above;
- a packet size that matches the UDP payload;
- at least one whole sample or `bfp8` block, and padding of less than one word. Only a packet
  with T set may be empty.

If nothing plays and `produced` in `StatusTick` stays 0, check these first.
