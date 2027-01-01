# Using the board with UHD programs

Programs written for a USRP, such as GNU Radio's USRP blocks, can use the board too.
[SoapyUHD](https://github.com/pothosware/SoapyUHD) passes their calls to the SoapySDR
module. A program that supports SoapySDR itself needs none of this: use `driver=plutosky`
there, as [soapy-usage.md](soapy-usage.md) describes.

- [Installation](#installation)
- [First receive](#first-receive)
- [Device arguments](#device-arguments)
- [Gain, frequency and the other controls](#gain-frequency-and-the-other-controls)
- [Streams](#streams)
- [Differences from a USRP](#differences-from-a-usrp)
- [Troubleshooting](#troubleshooting)

> **Transmit:** a program that sets a transmit gain really transmits with it, and some start
> at a middle gain. Fit a dummy load or an attenuator to TX1 and TX2 first.

## Installation

First [install the SoapySDR module](../README.md#soapysdr-module) and check that
`SoapySDRUtil --find="driver=plutosky"` lists the board. Then install SoapyUHD and UHD's own
programs. On Ubuntu 24.04:

```sh
sudo apt install uhd-soapysdr uhd-host
```

UHD programs for Python also need `python3-uhd`. UHD's FPGA images are not needed.

## First receive

```sh
uhd_find_devices --args "type=soapy,driver=plutosky"
/usr/libexec/uhd/examples/rx_samples_to_file --args "type=soapy,driver=plutosky" \
    --rate 1e6 --freq 100e6 --type float --nsamps 1000000 --file samples.cf32
```

The first command lists the board. The second writes one second of samples to a file. The
board starts with automatic gain, so the command sets none. Its option `--gain` works only
with UHD 4.7 and newer, and Ubuntu 24.04 has 4.6.

In other programs, put `type=soapy,driver=plutosky` into the field for the device address or
device arguments.

## Device arguments

Always give both `type=soapy` and `driver=plutosky`. With `type=soapy` the module knows that a
UHD program is asking, and with `driver=plutosky` it says why it cannot open a board.

All [device arguments](soapy-usage.md#device-arguments) of the module work here, for example
`type=soapy,driver=plutosky,addr=192.168.200.10,wire=bfp8`. These matter most:

| Argument | Effect |
|---|---|
| `addr` | Address of the board. Without it the module searches the network |
| `serial` | Picks one of several boards, by the serial that `uhd_find_devices` lists |
| `wire` | Sample format on the network, see [Streams](#streams) |
| `hardware` | Model name that the program sees instead of `PlutoSky R1`. Some programs want a certain one, osmo-trx for example `B200` or `B210` |
| `clock_source`, `time_source` | Only `internal`, and `none` for the time. Anything else keeps the board from opening |
| `master_clock_rate` | Accepted and reported back, but has no effect |

One UHD device holds one board, so `addr0`, `addr1` and the like find nothing. Several blocks
of one program that open the board at the same address share it. The arguments of the first
one count for all of them. If the board is connected by both Ethernet and USB, give every
block the same `addr`.

## Gain, frequency and the other controls

| Control | What happens |
|---|---|
| Transmit gain | 0 to 89.75 dB, and 0 until the program sets it. The board uses it while it transmits. The [scale](soapy-usage.md#transmit-gain) is not a USRP's |
| Receive gain | -10 to 73 dB, [less in each band](soapy-usage.md#receive-gain). Setting it turns automatic gain off, unless the program has turned that on itself |
| Automatic gain | `set_rx_agc` turns it on and off. A program that sets neither it nor a gain gets what the board has, which is automatic gain after a start |
| Frequency | 70 MHz to 6 GHz. Both channels of a direction share one oscillator |
| LO offset | Accepted, but the oscillator then moves to the frequency itself: the board cannot shift the samples digitally |
| Bandwidth | 200 kHz to 56 MHz. A value outside becomes the nearest one, with a warning. It does not follow the sample rate, and 0 leaves it as it is |
| Antenna | `RX2`, `RX1` and `TX/RX` are accepted, but each channel has one port. Channel 0 is RX1 and TX1 on the board, channel 1 is RX2 and TX2 |
| DC offset, I/Q balance | The board corrects both itself. UHD warns that they cannot be set |

The gain of both directions is called `PGA`.

## Streams

- **Sample rate:** 16.277 kS/s to 15.36 MS/s per channel, or to 30.72 MS/s on channel 0
  alone. Set the rates before the streams run. When the rates of the two directions
  [do not go together](soapy-usage.md#sample-rate-and-wire-format), the one set last counts,
  and a stream of the other direction does not open or start until its rate is set again.
- **Format in the program:** `fc32` or `sc16`. `sc16` fills all 16 bits, as with a USRP.
- **Format on the network:** `sc12` selects `cs12` and `sc8` selects `cs8`. With UHD's default,
  `sc16`, the device argument `wire` counts, and `cs12` without it. `cs12` keeps all 12 bits,
  and `wire=bfp8` suits high rates.
- **Channels:** one stream for each direction. For two channels, open one stream with
  channels 0 and 1, in that order. The subdevice specification is ignored.
- **Samples per packet:** read them with `get_max_num_samps()`. The argument `spp` is ignored.
- **Bursts at a set time:** samples that come too late for their time are dropped and give a
  time error, which an acknowledgement can follow. Further sends of the same burst have no
  time of their own. They are transmitted at once, and so later than planned. To transmit
  nothing at a wrong time, send the burst with one call.
- **End of a transmission:** letting go of the transmit streamer waits until everything sent
  has played, for a minute at most. A burst that fills the transmit queue long before its time
  is an exception. It has to have the end-of-burst mark on its last samples, or the module
  drops it with a warning.

## Differences from a USRP

- Timed commands are not supported. A frequency or gain change applies at once, and the
  module warns about it once. Receive starts and transmit bursts at a set time work.
- The rate cannot change while a stream runs, in either direction. Stop the streams first.
  A new rate takes three to four seconds to set, because the board calibrates, and up to
  twice that when a program changes both directions.
- A receive command replaces the one before it, also when that one is still waiting for its
  time. Read all samples of one command before you give the next.
- A receive start whose time has passed starts at once, without a late-command error. The
  times of the samples are right.
- The acknowledgement of a transmit burst comes up to 10 ms after its last sample.
- A send of no samples that ends a burst takes up one sample period. A burst that starts
  exactly at the end of the one before needs the end-of-burst mark on the last samples.
- There is no input for an external clock or PPS signal. `set_time_next_pps` sets the time
  at once.

SoapyUHD itself has a few limits too:

- A program must let go of its streamers before the device, or it crashes with SoapyUHD
  0.4.2 and older. In Python, `del` the streamer first.
- When the board stops a transmit stream on its own, `send()` fails until the program calls it
  once without samples and with the end-of-burst mark.
- When receive loses samples, SoapyUHD can return an overflow together with valid samples.
  Reading `get_max_num_samps()` samples at a time avoids that.

## Troubleshooting

**"No devices found".** With `driver=plutosky` in the arguments, a warning above this message
says why: no answer from the address, a board with another serial, or nothing found by the
search. Without such a warning, SoapyUHD or the module is missing:

- `uhd_find_devices --args "type=soapy"` lists every SoapySDR device that UHD can use.
- `SoapySDRUtil --find="driver=plutosky"` must list the board. If it does not, see the
  [module's troubleshooting](soapy-usage.md#troubleshooting).

**The program does not accept the board.** It may look for the model name of a USRP. Try
`hardware=B200` or `hardware=B210`.

**The transmitted signal has the wrong timing against receive.** Some programs correct for the
delay of the USRP they expect. `tools/rx_delay_measure.py` measures the delay from transmit to
receive and prints the `rx_time_offset_ns` that matches osmo-trx's B200. It leaves the receive
channel in manual gain.

**Samples are lost or bursts are late.** The causes are the same as for SoapySDR programs:
[Troubleshooting](soapy-usage.md#troubleshooting).
