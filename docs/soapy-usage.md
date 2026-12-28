# Using the SoapySDR module

The SoapySDR module `plutosky` makes the board a radio with two receive and two transmit
channels, full duplex, with timestamped streams. On the board a program called the daemon
(`plutosky-streamd`) controls the radio, and the module talks to it over the network.
`plutosky_probe`, which is installed with the module, checks both from the command line.

- [Installation](#installation)
- [First receive](#first-receive)
- [Sample rate and wire format](#sample-rate-and-wire-format)
- [Frequency, bandwidth and gain](#frequency-bandwidth-and-gain)
- [Transmit](#transmit)
- [Programs without stream arguments, SoapyRemote and UHD](#programs-without-stream-arguments-soapyremote-and-uhd)
- [Troubleshooting](#troubleshooting)
- [Reference](#reference)

## Installation

The [README](../README.md#soapysdr-module) has the commands to build and install the
module. `SoapySDRUtil --info` then shows `plutosky` under "Available factories". The same
command lists the folders in which SoapySDR looks for modules. If the module is in another
one, name that in `SOAPY_SDR_PLUGIN_PATH`.

A build tree works without installing:

```sh
export SOAPY_SDR_PLUGIN_PATH=$PWD/soapy/build
soapy/build/plutosky_probe --find
```

With several copies of the module, SoapySDR uses the first one it finds, and it looks into
its own folder first. To use a build tree while the module is installed too, also set
`SOAPY_SDR_ROOT` to the same folder. SoapySDR then finds no other installed module either.

## First receive

```sh
SoapySDRUtil --find="driver=plutosky"
plutosky_probe --rate --args=driver=plutosky --rate=1000000
```

The first command lists the board. The second receives for two seconds and prints a line
that starts with `RESULT`, in which `overflows`, `timeouts` and `errors` should be 0.

The same in Python, with the SoapySDR bindings (`python3-soapysdr` on Ubuntu) and NumPy.
The program writes 0.1 s of samples to a file:

```python
import numpy as np
import SoapySDR
from SoapySDR import SOAPY_SDR_CF32, SOAPY_SDR_RX

sdr = SoapySDR.Device("driver=plutosky")
sdr.setSampleRate(SOAPY_SDR_RX, 0, 1e6)
sdr.setBandwidth(SOAPY_SDR_RX, 0, 1e6)
sdr.setFrequency(SOAPY_SDR_RX, 0, 100e6)
sdr.setGainMode(SOAPY_SDR_RX, 0, False)    # manual gain
sdr.setGain(SOAPY_SDR_RX, 0, 40)

stream = sdr.setupStream(SOAPY_SDR_RX, SOAPY_SDR_CF32, [0])
sdr.activateStream(stream)
block = np.empty(sdr.getStreamMTU(stream), np.complex64)
samples = []
while sum(map(len, samples)) < 100000:
    result = sdr.readStream(stream, [block], len(block), timeoutUs=1000000)
    if result.ret < 0:
        raise SystemExit(SoapySDR.errToStr(result.ret))
    samples.append(block[:result.ret].copy())
sdr.deactivateStream(stream)
sdr.closeStream(stream)
np.concatenate(samples).tofile("samples.cf32")
```

One `readStream` call returns the samples of one packet at most, which is what
`getStreamMTU` gives, so read in a loop.

**Without a board**, `python3 tools/fake_daemon.py` stands in for one on the same computer
and sends a tone. It needs the packages `python3-grpcio` and `python3-protobuf`, and
[tools/README.md](../tools/README.md#without-a-board) has more about it. Open it with
`driver=plutosky,addr=127.0.0.1`.

## Sample rate and wire format

The range is 16.277 kS/s to 15.36 MS/s per channel, or to 30.72 MS/s on channel 0 alone.
Above 15.36 MS/s a stream that includes channel 1 fails to open.

The stream argument `wire` selects how the samples are packed on the network. The default,
`cs12`, keeps all 12 bits of the converters. The others need less of the network and
suit high rates:

| `wire` | Bits | Payload bytes per sample | Network load at 30.72 MS/s | Formats for the program |
|---|---|---:|---:|---|
| `cs12` | 12 | 3 | 772 Mbit/s | `CF32`, `CS16`, `CS12` |
| `cs8` | 8 | 2 | 514 Mbit/s | `CF32`, `CS16`, `CS8` |
| `bfp8` | 8, with a common exponent for each 16 samples | 2.06 | 531 Mbit/s | `CF32`, `CS16` |

`bfp8` keeps weak signals better than `cs8`, because the exponent follows the level. The
network load includes all headers. [wire-formats.md](wire-formats.md) describes the
packings.

In both directions at once, the wire format decides which rates the board sustains:

| `wire` | One channel | Two channels, each |
|---|---|---|
| `cs12` | 20 MS/s | 12.5 MS/s |
| `cs8` | 30.72 MS/s | not measured |
| `bfp8` | 30.72 MS/s | 15.36 MS/s |

Most runs at these rates lost nothing. Some runs of 10 s with `cs12` had up to eight
transmit underflows. At 25 MS/s, or 13 MS/s with two channels, `cs12` loses a few transmit
packets, and each loss reports an underflow. From about 28 MS/s, or 14 MS/s with two
channels, it loses many, and receive samples too. Receive alone and transmit alone are not
limited this way. The computer and its network card have to keep up as well.

Rules for setting a rate:

- `setSampleRate` sets its direction for both channels. A rate cannot change while a
  stream runs, but setting the rate already in force is accepted. So an application can
  set the rate again each time it starts a direction.
- Receive and transmit rates may differ when a rate from 520.834 kS/s to 15.36 MS/s is a
  whole multiple of both and at most 32 times each. 7.68 MS/s receive goes with 15.36 MS/s
  transmit, for example, and with 15.36 MS/s in one direction the other needs at least
  480 kS/s. A direction that the application has not set follows the other.
- When both are set and no such rate exists, such as 10 MS/s with 4 MS/s, the direction set
  first takes the new rate, and its streams fail until it is set again.
- The wire format is fixed when a stream opens. To change it, close the stream and set it
  up again.

## Frequency, bandwidth and gain

After the board starts, both directions are at 2.4 GHz and 10 MS/s with 18 MHz bandwidth,
and both receive channels are in automatic gain (`slow_attack`). The board keeps its
settings when a program ends, except the transmit gain. So set everything that your
program needs. The bandwidth does not follow the sample rate.

| Setting | Range |
|---|---|
| Frequency | 70 MHz to 6 GHz (AD9361), 325 MHz to 3.8 GHz (AD9363) |
| Bandwidth | 200 kHz to 56 MHz (AD9361), 200 kHz to 20 MHz (AD9363) |
| Receive gain | -10 to 73 dB in 1 dB steps, less in each band (see below) |
| Transmit gain | 0 to 89.75 dB in 0.25 dB steps |

The board refuses a frequency, a bandwidth or a transmit gain outside its range. Each
channel has one antenna name, `A_BALANCED` for receive and `A` for transmit, so there is
nothing to choose.

### Frequency

Both channels of a direction share one oscillator (LO). Timed tuning is not supported: a
tuning or gain command applies at once.

Moving the transmit frequency mutes a running transmission while the radio calibrates.
Moving the receive frequency does not.

At high frequencies the receive and transmit oscillators disturb each other when they are
less than a few MHz apart but not equal. At 5.8 GHz the products reach -27 dBc up to
0.5 MHz apart, -35 dBc at 1 MHz and -54 dBc at 6 MHz. Use the same frequency for both
directions or keep them further apart.

### Bandwidth

The analog filter covers 0.4 to 56 MHz on receive and 1.25 to 40 MHz on transmit.
`setBandwidth` accepts values outside that too, but there only the transceiver's digital
filter follows the request. Any change of the bandwidth mutes a running transmission for a
moment.

### Receive gain

While automatic gain runs, `setGain` changes nothing. Call `setGainMode` with `false`
first, then `setGain`.

| Mode | Behaviour |
|---|---|
| `manual` | `setGain` sets the gain |
| `slow_attack` | Follows the level of the signal. Suits continuous signals and signals that fade |
| `fast_attack` | Settles quickly on a signal and then holds its gain until the level rises by about 10 dB or falls by about 15 dB. When the signal ends it returns to the highest gain. Suits bursts |

`setGainMode` with `true` selects `slow_attack`, unless the channel already runs
`fast_attack`. The setting [`gain_mode`](#settings) selects any of the three. Switching to
`slow_attack` or `fast_attack` interrupts the running streams of both directions for about
2 ms and, like a bandwidth change, can shift the phase between transmit and receive.
Switching to `manual` does not.

The range of the manual gain depends on the frequency:

| Receive frequency | Gain |
|---|---|
| Up to 1.3 GHz | -1 to 73 dB |
| Above 1.3 GHz, up to 4 GHz | -3 to 71 dB |
| Above 4 GHz | -10 to 62 dB |

A value outside it is clamped, and `getGain` returns the gain in use: 73 dB at 5.8 GHz
reads back as 62 dB. `getGainRange` always gives -10 to 73 dB, because the frequency can
change.

### Transmit gain

The scale is relative: 0 dB is the highest attenuation, and 89.75 dB none. The last 10 dB
add only 6 to 9 dB of output and distort strongly. For a clean signal stay below about
80 dB and measure the output.

The module keeps the gain that was set and applies it each time a stream starts. While no
transmit stream runs, `getGain` reads 0 dB. Stopping the stream turns the transmitter off,
which a gain of 0 dB does not.

The transmitters calibrate when the daemon starts, when the sample rate crosses 15.36 MS/s
and when the transmit frequency moves by more than 100 MHz. The calibration listens through
the receiver of the same channel. A strong station on that antenna, such as FM radio or a
mobile network, can disturb its check. Tuning then takes up to about a second at low sample
rates, and the daemon logs that the calibration did not converge, although the correction
is usually as good as elsewhere.

## Transmit

**Fit a dummy load or an attenuator to the transmit ports, or make sure that you may
transmit on your frequency.** This program sends a tone of 0.1 s that starts 20 ms after
the board's present time, and waits until it has played:

```python
import numpy as np
import SoapySDR
from SoapySDR import (SOAPY_SDR_CF32, SOAPY_SDR_END_BURST, SOAPY_SDR_HAS_TIME,
                      SOAPY_SDR_TX)

rate = 1e6
sdr = SoapySDR.Device("driver=plutosky")
sdr.setSampleRate(SOAPY_SDR_TX, 0, rate)
sdr.setBandwidth(SOAPY_SDR_TX, 0, 1.25e6)
sdr.setFrequency(SOAPY_SDR_TX, 0, 915e6)
sdr.setGain(SOAPY_SDR_TX, 0, 40)

tone = 0.5 * np.exp(2j * np.pi * 100e3 / rate * np.arange(100000))
tone = tone.astype(np.complex64)

stream = sdr.setupStream(SOAPY_SDR_TX, SOAPY_SDR_CF32, [0])
sdr.activateStream(stream)
start = sdr.getHardwareTime() + 20000000    # nanoseconds
sent = 0
while sent < len(tone):
    flags = SOAPY_SDR_END_BURST | (SOAPY_SDR_HAS_TIME if sent == 0 else 0)
    result = sdr.writeStream(stream, [tone[sent:]], len(tone) - sent, flags, start)
    if result.ret < 0:
        raise SystemExit(SoapySDR.errToStr(result.ret))
    sent += result.ret

while True:
    status = sdr.readStreamStatus(stream, timeoutUs=1000000)
    if status.ret < 0:
        raise SystemExit(SoapySDR.errToStr(status.ret))
    if status.flags & SOAPY_SDR_END_BURST:
        break
sdr.deactivateStream(stream)
sdr.closeStream(stream)
```

- Times are nanoseconds of the board's clock, which `getHardwareTime` and `setHardwareTime`
  read and set.
- A write with `SOAPY_SDR_HAS_TIME` starts at its time. Without it, a write continues the
  burst. When there is none, it starts a new one 10 ms ahead, or after the samples still
  queued if those end later.
- A packet must reach the board about 1 ms before its time, or it is dropped as late. Write
  at least 2 to 3 ms ahead.
- End every burst with `SOAPY_SDR_END_BURST`, on the last write or on a write of no samples
  right after it.
- `readStreamStatus` reports late packets and underflows, and the end of the burst once its
  last sample has played. Close the stream after that, because closing it discards what is
  still queued.

`plutosky_probe --tx` sends timed bursts too. It has no option for the gain, so its tone
goes out at the highest attenuation.

### Bursts in detail

Ending a burst:

- A write of no samples with `SOAPY_SDR_END_BURST` ends the open burst at the tick after its
  last sample, and a time on that write is ignored. Send it as soon as the last samples are
  written: one that reaches the board after the burst has played counts as an underflow and
  a late packet. With no burst open the write does nothing, and neither does one that
  follows a stop for lack of writes, which already ended the burst.
- This empty end takes up one sample period. A timed burst after it must start at least one
  sample after the last one ended, or its first packet is dropped as late. To run bursts
  together, end the first one with its last samples instead.
- Writes can have any length. `bfp8` goes out in blocks of 16 samples, 8 per channel with
  two channels. What a write leaves of a block waits for the next write and is padded with
  zeros only at the end of a burst or before a gap in it. The odd sample of a one-channel
  `cs8` write waits the same way. Without `SOAPY_SDR_END_BURST` these samples can be
  dropped.

Pauses and late writes:

- A gap within a burst plays as zeros.
- When a program pauses for so long that a burst without a time runs out of samples, or the
  board reports late packets, the burst goes on 10 ms ahead of the board's clock. The gap is
  reported as an underflow.
- A burst with a time keeps its times. After a pause, the samples whose time has passed are
  dropped, with time errors, until the program has caught up. The end of the burst is still
  sent. If writes without a time stay late for a second, the program is not catching up,
  and the burst goes on like one without a time.
- If a timed write times out before it has sent anything, the next write without a time
  starts at the time that was asked for. A program that gives up on such a burst should
  give the next one a time of its own.

Deactivating the stream:

- Samples of an open burst that are queued still play, and the burst then ends. The end
  needs room in the transmit window. If a full window is still waiting for its start time
  and no room comes free within 100 ms, the stream stops and the queued samples are lost.
- The stream stays started for half a second after a burst has ended, so the next burst can
  follow quickly, or for up to an hour until its queued bursts have played. Changing the
  sample rate waits about one second at most for them and discards what cannot play in that
  time. To stop transmitting at once, close the stream.

Setting the clock:

- Set the board's clock while transmit is deactivated. Queued samples keep their old times,
  so setting the clock discards what a deactivated stream has queued. An active stream
  keeps its queue and drops the samples that the new time has passed as late. Untimed writes
  then go on by the new time.
- After a step back, samples stamped before the end of the queue are held behind it and then
  dropped as late. After a step of more than a second that includes untimed writes.
- There is no PPS input and no external reference.

## Programs without stream arguments, SoapyRemote and UHD

Some programs have no field for stream arguments. For those, put `wire`, `mtu` and
`rx_queue` into the device arguments, for example `driver=plutosky,wire=bfp8`. They are then
the defaults of every stream, and `getNativeStreamFormat` names a format that goes with that
`wire`. A wire format or MTU that the board does not have keeps the device from opening.

Other programs send stream arguments through `writeSetting`, including a `0` for numbers
that they have no value for. The module takes those as defaults for the next stream, ahead
of the device arguments, and ignores a rate limit or queue depth that is not positive.
`writeSetting(key, value)` sets them for receive streams only. For transmit streams, and
that includes both rate limits, use `writeSetting(SOAPY_SDR_TX, channel, key, value)`, which
counts for both channels.

In a program that has both, a menu for the sample format does not set `wire`: choose `wire`
among the stream arguments, then stop and start the stream.

### SoapyRemote

[SoapyRemote](https://github.com/pothosware/SoapyRemote) gives programs access to a
SoapySDR device on another computer.

- It opens a stream in the native format by default. So give it `wire` as a device argument,
  not as a stream argument.
- Its own `remote:mtu` is the opposite: as a device argument it reaches the module as `mtu`,
  so pass it as a stream argument.
- Where it converts samples itself, it always takes `CS16` to fill all 16 bits. With the
  device argument `cs16_scale=16` a program sees the same levels with and without
  SoapyRemote, whatever the wire format.

### UHD programs

Programs written for UHD can use the board through SoapyUHD, with device arguments such as
`type=soapy,driver=plutosky`.

- `CS16` samples then fill all 16 bits, as UHD programs expect.
- The over-the-wire format of the program selects `wire`: `sc8` gives `cs8`, and `sc12` gives
  `cs12`. With UHD's default, `sc16`, the `wire` of the device arguments counts.
- They cannot set a gain. SoapyUHD passes on named gain stages only, and the module lists
  none, because the transceiver has one overall gain per channel. The gain range reads as 0
  to 0 dB, and a gain request changes nothing and reports no error.
- Some programs look for a certain model. The device argument `hardware` sets the name that
  they see, `B200` or `B210` for osmo-trx, for example.
- `tools/rx_delay_measure.py` measures the delay from transmit to receive and the
  `rx_time_offset_ns` that matches a reference device such as osmo-trx's B200. It leaves the
  receive channel in manual gain.

## Troubleshooting

**No board is found.** `SoapySDRUtil` prints "No devices found!" for several causes:

- `SoapySDRUtil --info` must show `plutosky` under "Available factories". If it does not,
  see [Installation](#installation).
- The board must answer `ping` at its address, `192.168.200.10` unless you have changed it.
  [install-sd.md](install-sd.md#if-the-board-does-not-answer) helps when it does not.
- The search is a broadcast. A router does not pass it on, and a firewall on the computer
  can block the answer. Try the address:
  `SoapySDRUtil --find="driver=plutosky,addr=192.168.200.10"`. If that works, use `addr=` in
  your programs too.

**The device opens, but no samples arrive.** The module accepts packets only from the IPv4
address that it uses for control, and logs a warning when it drops the first other one. A
board behind network address translation, or one that sends from a second address, loses
every packet. Set `addr=` to the address that the packets come from. The computer must be in
the same Ethernet network as the board, without a router between them.

**Receive loses samples (overflow).** `readStream` returns `SOAPY_SDR_OVERFLOW` once at the
place where samples are missing, whether the board, the network or a full `rx_queue` lost
them. The next call returns the first sample after the gap with its time.

- Connect the board directly to a Gigabit port of the computer, or through a Gigabit switch.
- Take a lower rate, or `wire=bfp8` or `wire=cs8`.
- Give Linux a larger network buffer. The module asks for 16 MB but gets only what
  `net.core.rmem_max` permits, and logs a warning when that is less. Many distributions set
  about 0.2 MB, which holds only a few milliseconds at high rates:

  ```sh
  sudo sysctl -w net.core.rmem_max=16777216
  ```

  This lasts until the computer restarts. For a permanent change, put
  `net.core.rmem_max=16777216` into a file such as `/etc/sysctl.d/90-plutosky.conf`.

**Transmit reports underflows or late packets.** The program does not write fast enough or
not early enough. Write larger blocks and further ahead, and see the rates in
[Sample rate and wire format](#sample-rate-and-wire-format). A transmit packet that the
network lost is reported as an underflow too.

**`setGain` has no effect.** The receive channel is in automatic gain: see
[Receive gain](#receive-gain).

**Transmit streams are refused.** `getHardwareInfo` then reports `tx_calibrated=false`: the
daemon could not align the transmit side of the link between the FPGA and the transceiver,
or a sample-rate change failed. Set another sample rate or restart the daemon, and open the
device again, because the module reads this value only when it opens. If it is still `false`,
the [daemon's log](install-sd.md#read-the-log) names the cause. After a failed alignment,
receive works as usual.

**A second stream is refused.** The board runs one receive stream and one transmit stream at
a time, also when the first one does not run. Close that one first. The two directions do
not depend on each other.

**The stream stops with `SOAPY_SDR_STREAM_ERROR`.**

- When the board stops a stream on its own, for example because its Ethernet link went down,
  `readStream` returns this error after the samples it still had, and `writeStream` at once.
  `activateStream` starts the stream again.
- When the control connection ends, or the board has answered nothing for 8 to 12 seconds,
  all streams return it. Close them and set them up again once the board is back. They can
  be replaced one at a time.
- `deactivateStream` returns it when the board does not stop the stream. The stream counts
  as deactivated all the same. `closeStream` always closes the stream on the computer and
  logs what the board refused.

**Calls that need the sample rate fail.** After a sample-rate change that failed, the board
has no valid sample rate. The device still opens, with a warning, so that a program can set
one.

## Reference

### Device arguments

| Argument | Default | Effect |
|---|---|---|
| `addr` | Found by a search | IPv4 address of the board. Streams refuse a host name |
| `port` | 30000 | TCP port of the daemon, used with `addr` |
| `discovery_port` | 30001 | UDP port of the search, used without `addr` |
| `serial` | Any board | Serial of the board to open, as `SoapySDRUtil --find` lists it or as a UHD application sees it. With `addr`, a board there with another serial is refused |
| `wire`, `mtu`, `rx_queue` | As for a stream | Defaults for streams that do not name their own |
| `cs16_scale` | `12`, or `16` through UHD | Scale of `CS16` samples, see [Sample formats](#sample-formats) |
| `rx_time_offset_ns` | 0 | Subtracted from receive timestamps, rounded to whole samples |
| `duplex_tx_rate_limit_sps` | 10 MS/s | Highest rate at which transmit packets are sent while receive is active |
| `tx_only_rate_limit_sps` | 36 MS/s | The same without a receive stream |
| `hardware` | Serial of the board | Name that a UHD application sees |

Without `addr`, the module opens the first board that answers, or with `serial` the first
one that has that serial.

Neither rate limit holds a stream below its sample rate. While less than half of the
transmit window is queued on the board, a stream may send 5% faster than its sample rate to
catch up, and up to twice as fast while its packets are about to arrive too late.

### Stream arguments

| Argument | Default | Values |
|---|---|---|
| `wire` | `cs12` | `cs12`, `cs8`, `bfp8` |
| `mtu` | 1500 | 1500. The board's Ethernet controller takes frames of about 3980 bytes at most, and no size above 1500 has been validated |
| `rx_queue` | 1024 | Receive packets buffered before data is lost |

`cs16_scale` and the two rate limits work as stream arguments too. A stream argument wins
over `writeSetting`, and that over the device argument.

Channel 0 is RX1 and TX1, channel 1 is RX2 and TX2. A two-channel stream needs the channel
list `{0, 1}`, in that order. Both channels share
each packet, so each gets half of its samples. A one-channel stream uses channel 0 or, up to
15.36 MS/s, channel 1.

| `wire` | Samples per packet, one channel |
|---|---|
| `cs12` | 481 |
| `cs8` | 722 |
| `bfp8` | 688 |

### Sample formats

Samples have 12 bits. The full scale of `CF32` is 1.0.

`CS16` holds the 12-bit value as it is, up to 2047. With `cs16_scale=16` it fills all 16
bits.

A `CS12` sample in memory is a 24-bit little-endian word with I in the low 12 bits and Q in
the high 12, as other SoapySDR modules and SoapyRemote have it:

| Byte | High 4 bits | Low 4 bits |
|---|---|---|
| 0 | I[7:4] | I[3:0] |
| 1 | Q[3:0] | I[11:8] |
| 2 | Q[11:8] | Q[7:4] |

### Stream calls

- `activateStream` with `SOAPY_SDR_HAS_TIME` starts a receive stream at that time. With
  `numElems` above 0 the stream delivers that many samples and sets `SOAPY_SDR_END_BURST`
  with the last ones.
- `readStream` returns the time of the first sample it returns. A step that comes from
  setting the board's clock is not reported as a loss. Within a second of setting the clock,
  a loss can be taken for that step.
- A time-out of more than a day, in any of the stream calls, counts as a day.

`readStreamStatus` returns:

| Value | Meaning |
|---|---|
| 0, with `SOAPY_SDR_END_BURST` in the flags | A burst has finished playing |
| `SOAPY_SDR_TIME_ERROR` | A transmit packet was late and was dropped |
| `SOAPY_SDR_UNDERFLOW` | Transmit ran out of samples, or a transmit packet was lost |
| `SOAPY_SDR_OVERFLOW` | Receive lost samples |
| `SOAPY_SDR_STREAM_ERROR` | The stream stopped on its own |
| `SOAPY_SDR_TIMEOUT` | Nothing to report |

### Settings

`getSettingInfo` lists these settings, and `writeSetting(key, value)` changes them:

| Setting | Values | Meaning |
|---|---|---|
| `gain_mode` | `manual`, `slow_attack`, `fast_attack` | Receive gain control |
| `rfdc_tracking` | `true`, `false` | RF DC offset tracking |
| `bbdc_tracking` | `true`, `false` | Baseband DC offset tracking |
| `quadrature_tracking` | `true`, `false` | Receive quadrature (I/Q) tracking |
| `tx_auto_cal` | `true`, `false` | Automatic transmit calibration |
| `rate_governor` | `nominal`, `highest` | Clock plan of the converters. `nominal` suits normal use |

`gain_mode` belongs to a receive channel: write it with
`writeSetting(SOAPY_SDR_RX, channel, "gain_mode", value)`. Without a channel it sets
channel 0. The others are for the whole board. A new `rate_governor` takes effect with the
next `setSampleRate` while no stream runs, also for the rate already set.

### Sensors

| Sensor | Scope | Meaning |
|---|---|---|
| `temperature_c` | Device | Temperature of the transceiver chip |
| `rssi` | Receive channel | Level at the receive port, in dB below a fixed reference: lower is stronger |
| `lo_locked` | Direction | Synthesizer lock |
| `rx_lo_locked`, `tx_lo_locked` | Device | Synthesizer lock per direction |
| `fir_factor` | Device | Decimation of the receive FIR filter |
| `fir_taps` | Device | The 128 coefficients of the receive FIR filter, separated by commas |

`rssi` takes the receive gain into account, so it stays the same when only the gain changes,
and it says nothing about how close the samples are to full scale. The reference depends on
the frequency and is not calibrated in dBm. When the samples are more than about 45 dB below
full scale, the reading no longer follows the signal.

### `plutosky_probe`

| Mode | What it does |
|---|---|
| `--find` | Lists the boards |
| `--probe` | Prints what the module says about a board |
| `--rate` | Receives and counts losses |
| `--tx` | Sends timed bursts of a tone |
| `--duplex` | Receives, and transmits silence at the lowest gain |

```sh
plutosky_probe --probe  --args=driver=plutosky,addr=192.168.200.10
plutosky_probe --duplex --args=driver=plutosky --rate=12500000 --channels=0,1
```

The last line of a run starts with `RESULT`. With exit code 2 the tool stopped with an error,
for example because no board answers, and prints no such line. The exit code is 1 when
`--find` found no board, when no samples moved, or when a read or write failed. Only
`--duplex` also returns 1 when samples were lost. After `--rate` look at `overflows`, and
after `--tx` at `late` and `underrun`. The tool refuses options that the mode does not use;
`--help` lists them. `--log=7` also shows the timing of every transmit burst.
