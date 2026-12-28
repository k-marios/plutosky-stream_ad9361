# Control protocol

The daemon on the board serves the gRPC service `plutosky.v1.Control` on TCP port
30000, over plain HTTP/2 without TLS. It is defined in
[`proto/plutosky/v1/control.proto`](../proto/plutosky/v1/control.proto). Samples do not
use this service: they move as VITA 49.2 packets over UDP, as
[wire-formats.md](wire-formats.md) describes.

The protocol has no authentication. [security.md](security.md) says what that means and
how to restrict access.

## Writing a client

The SoapySDR module is a complete client. For one of your own, generate the code from
the proto file. For Python, with `grpcio-tools`:

```sh
python3 -m grpc_tools.protoc -I proto --python_out=. --grpc_python_out=. plutosky/v1/control.proto
```

[`tools/control.py`](../tools/control.py) is a small Python client that needs no
generated code. A client makes these calls in this order:

1. `GetInfo`, which needs no session.
2. `Session`. Keep the call open for as long as you use the board.
3. `SetSampleRate`, `SetFrequency` and `SetBandwidth`, then `SetGainMode` and `SetGain`.
4. `OpenStream`, then one empty VITA packet to the `data_port` of the reply.
5. `StartStream`, then receive or send samples.
6. `StopStream` and `CloseStream`.

Without a board, `plutosky-streamd --fake` answers these calls on a computer
([daemon/README.md](../daemon/README.md#building)), but sends no samples.
[`tools/fake_daemon.py`](../tools/README.md) sends samples and covers most of the calls.

## Discovery

A UDP datagram to port 30001 with the payload `plutosky-stream?`, broadcast or sent to
the board, is answered with a `DiscoveryReply`: name, serial, version, control port and
MAC address. Any host can send such a reply, so give the address of the board directly
on networks that you do not trust.

## Sessions

Calls that only read need no session. Calls that change the radio or a stream must send
the metadata key `plutosky-session`, set to the id of an open session.

`Session` is a bidirectional stream. The client sends `SessionStart` once, as its first
message, and the daemon answers with `SessionOpened` and the session id. The session
lasts as long as the call. Keep the sending side open and go on reading the events: when
the client closes its sending side, the session ends.

- The session id only tells sessions apart. It is no secret and no login.
- The daemon serves at most `--max-sessions` sessions at once, 8 by default, and refuses
  another one with `RESOURCE_EXHAUSTED`.
- The first call from a session that changes the radio or a stream takes control of the
  radio. While the session in control has a running stream, another session's call fails
  with `FAILED_PRECONDITION`. Otherwise the other session takes over, which closes the
  streams of the first one. A call that names an unknown stream or channel, or a value
  out of range, fails without taking control.
- When the session in control ends, its streams close, the transmitter turns off and a
  loopback set with `SetLoopback` goes off. All other settings stay.
- A client that no longer answers HTTP/2 keepalive pings loses its session after about
  8 s: the daemon sends a ping after 2 s without traffic and waits 6 s for the reply.

While the session in control has open streams, the daemon sends a `StatusTick` with the
counters of every stream, each 10 ms by default. The message `SetStatusInterval` in the
same call sets the interval, from 1 to 1000 ms. Any other value ends the session with
`OUT_OF_RANGE`.

| Status counter | Receive | Transmit |
|---|---|---|
| `produced` | Packets written by the FPGA | Packets handed to the FPGA |
| `consumed` | Packets sent to the host | Highest timestamp plus sample count, over all channels, of the packets the FPGA has read into its sample buffer, late ones included. It does not go back when the clock does. The buffer holds 65536 samples, so a packet can play well after this |
| `late` | | Packets dropped because their timestamp had passed |
| `underrun` | | Sample periods for which an open burst had nothing to send |
| `overflow` | Samples dropped because no slot was free. Those that pass before `at_ticks` do not count | |
| `gaps` | | Breaks in the packet count |

The counters start at 0 with each `StartStream`. When a stream stops on its own, for
example because the Ethernet link went down, one `StatusTick` has a text in the field
`error` of that stream. The text does not name the cause. Send `StopStream` before you start it again.

## Radio

`GetInfo` returns the serial, version, transceiver model (`chip`), channel count, the ranges for
rate, frequency and bandwidth, whether transmit is calibrated, the wire formats and the
MTUs. Every call that sets something returns the value that the radio took.

| RPC | Request |
|---|---|
| `SetFrequency`, `GetFrequency` | `dir`, `chan`, `hz` |
| `SetSampleRate`, `GetSampleRate` | `hz`, `dir` (optional) |
| `SetBandwidth`, `GetBandwidth` | `dir`, `chan`, `hz` |
| `SetGain`, `GetGain`, `SetGainMode`, `GetGainMode` | `dir`, `chan`, `db` or `mode` |
| `ListAntennas`, `SetAntenna` | `dir`, `chan`, `name` |
| `SetLoopback` | `on` |
| `GetHardware`, `SetHardware` | `HardwareState` |
| `GetHardwareTime`, `SetHardwareTime` | `ticks` |
| `GetSensors` | |

After the daemon starts, both directions are at 2.4 GHz, 10 MS/s and 18 MHz bandwidth.
Receive is in slow-attack gain control, and the transmit gain is 0 dB. Settings stay when
a session ends, until the daemon starts again, except the transmit gain and the loopback.
So a client should set everything that it needs.

Each channel has one antenna name: `A_BALANCED` for receive and `A` for transmit.

### Frequency and bandwidth

- Both channels of a direction share one synthesizer.
- The ranges follow the transceiver model that the daemon was started with (`--chip`). A
  frequency or bandwidth outside them fails with `OUT_OF_RANGE`.
- Moving the transmit frequency, and any bandwidth change, mutes a running transmission
  while the radio calibrates. Moving the receive frequency does not. After such a change
  that failed, the transmitter stays off, with its gain at 0 dB, until a client sets the
  gain and starts a transmit stream again.
- `SetFrequency` fails with `UNAVAILABLE` when the synthesizer does not lock or the
  transmit calibration cannot run. Repeat the request to try again.
- A transmit calibration that runs but does not converge is no error. The daemon logs for
  which transmitter. Its image and LO leakage may then stay uncorrected, or a strong
  signal at the receiver of the same channel only disturbed the check.
- The analog filter covers 0.4 to 56 MHz on receive and 1.25 to 40 MHz on transmit.
  `SetBandwidth` accepts and returns values outside that too, but there only the
  transceiver's digital filter follows the request.

### Gain

- Receive gain in manual mode is in whole dB. A value outside the gain table of the
  current frequency is clamped to it, and the reply has the value in use:

  | Receive frequency | Gain |
  |---|---|
  | Up to 1.3 GHz | -1 to 73 dB |
  | Above 1.3 GHz, up to 4 GHz | -3 to 71 dB |
  | Above 4 GHz | -10 to 62 dB |

- While automatic gain control runs, `SetGain` changes nothing and returns the current
  gain. In fast attack that is the gain in use at the moment, settled or not.
- Switching a receive channel to slow or fast attack pauses the radio for about 2 ms,
  which interrupts the running streams of both directions. Switching to manual does not,
  and neither does setting the mode that the channel already has.
- Transmit gain goes from 0 to 89.75 dB in steps of 0.25 dB, where 0 dB is the highest
  attenuation. A value outside that fails with `OUT_OF_RANGE`. Transmit has no automatic
  gain control, so `SetGainMode` fails with `UNAVAILABLE`.

### Sample rate

- `SetSampleRate` sets one direction, or both without `dir`, always for both channels. A
  change takes a few seconds, so give the call a deadline of at least 10 s.
- While a stream runs, a request that would change a rate fails with
  `FAILED_PRECONDITION`. One for the rate already in force succeeds and changes nothing.
- Receive and transmit rates may differ when a rate from 520.834 kS/s to 15.36 MS/s is a
  whole multiple of both and at most 32 times each. With 15.36 MS/s in one direction, for
  example, the other needs at least 480 kS/s. The transceiver runs at that common rate,
  and the FPGA divides it for each direction.
- When no such rate exists, `SetSampleRate` succeeds and gives the other direction the
  new rate too. If the session had set the rate that was replaced, `OpenStream` and
  `StartStream` for that direction fail with `FAILED_PRECONDITION` until its rate is set
  again. So compare `rx_hz` and `tx_hz` in the reply with the rates that you need. A
  direction whose rate the session has not set follows the other one.
- Above 15.36 MS/s only channel 0 runs, and both directions must have the same rate.
- Some rates read back a hertz low from the driver, 2.4 MS/s for example. The replies
  give the rate that was asked for. A rate one hertz short of one that goes with the
  other direction is taken as that one.
- A rate change turns a loopback off.

When a rate change fails halfway, the call returns `UNAVAILABLE`, and the board has no
valid sample rate. `GetInfo` then reports `tx_calibrated=false`, and calls that need the
rate fail with `UNAVAILABLE` and the message "the interface is not valid after a failed
sample-rate change". Set the rate again: when that succeeds, the settings, bandwidths and
receive gains are back as well. Set the time and the transmit gain again yourself. If the
message is "the radio re-initialisation failed; restart the daemon to recover", only a
restart of the daemon helps. A request that is refused for its value changes nothing.

### Time

- The timebase is a 64-bit counter at `tick_rate_hz`, which `GetSampleRate` and
  `SetSampleRate` report. One sample spans `rx_ticks_per_sample` or
  `tx_ticks_per_sample` ticks.
- `rx_delay_ticks` and `tx_delay_ticks` give the filter delay of each direction. They
  count the FPGA's rate filter and, when `tick_rate_hz` is 2083334 or more, the
  transceiver's FIR filter: 27 ticks on receive and 26 on transmit, or 25 above 20 MS/s.
  The FIR filter runs below that rate as well, but its delay is not counted there.
- A sample-rate change keeps the time of day to within a few milliseconds, at the new
  tick rate.
- When the radio's sample clock drops out in use, the FPGA sets the timebase to 0. The
  daemon writes an error to its log each time. The streams go on, but their samples are
  wrong until they are started again.

### Transmit on and off

- The transmitter turns on when a transmit stream starts and off when none runs. A gain
  of 0 dB is the highest attenuation, not off.
- Stopping or closing the transmit stream sets the gain of both channels to 0 dB, and so
  does a start that fails after the transmitter was on. Set the gain again before the
  next start. Receive streams do not touch it.
- `tx_calibrated` is false when the daemon could not align the transmit side of the link
  between the FPGA and the transceiver, when it was started with an option that leaves
  this out, such as `--rx-only-calibration`, or after a sample-rate change that failed.
  `OpenStream` for transmit then fails with `UNAVAILABLE`, and receive works as usual.

### Hardware state

`GetHardware` and `SetHardware` give access to the parts of the transceiver that are safe to
change while it runs:

| Field | Meaning |
|---|---|
| `rfdc_tracking` | RF DC offset tracking loop |
| `bbdc_tracking` | Baseband DC offset tracking loop |
| `quadrature_tracking` | Receive quadrature (I/Q) tracking loop |
| `tx_auto_cal` | Automatic transmit calibration |
| `rate_governor` | `RATE_GOVERNOR_NOMINAL` or `RATE_GOVERNOR_HIGHEST`, the clock plan of the converters |
| `fir_factor` | Decimation of the receive FIR filter, read-only |
| `fir_taps` | The 128 coefficients of the receive FIR filter, read-only |

- To change a setting, read `GetHardware`, change the field and send the whole message
  back with `SetHardware`. A tracking field or `tx_auto_cal` that is left out counts as
  `false` and turns that function off, and a `rate_governor` that is left out counts as
  nominal. The daemon writes only what differs from the current state.
- The settings stay when the sample rate changes.
- A new `rate_governor` takes effect with the next `SetSampleRate`. That can be for the
  rate already in force, but not while a stream runs. Until then `GetHardware` reports
  the new value while the converters keep their old clocks.
- The daemon designs the FIR filter for each rate and bandwidth. A request with other
  FIR values than the loaded ones fails with `INVALID_ARGUMENT` and changes nothing.
  Leave both fields out or send them back as they were.

### Sensors

- `rssi_dbfs` is not relative to full scale, in spite of its name. It is the level at the
  receive port in dB below a fixed reference, whatever the gain; see
  [soapy-usage.md](soapy-usage.md#sensors).
- `tx_rssi_db` means nothing on this board. It comes from the transceiver's transmit
  monitor, which is off.

## Streams

| RPC | Request | Reply |
|---|---|---|
| `OpenStream` | `dir`, `chans`, `format`, `mtu`, `host_ip`, `host_port` | `stream_id`, `data_port`, `samples_per_packet`, `window` |
| `StartStream` | `stream_id`, `at_ticks` (optional) | |
| `StopStream`, `CloseStream` | `stream_id` | |

- The board runs one receive stream and one transmit stream at a time. A second
  `OpenStream` in the same direction fails with `FAILED_PRECONDITION`, also when the
  first stream does not run. Close that one first.
- `chans` lists the channels in ascending order, each of them once. A packet carries them
  in that order. Any other list fails with `INVALID_ARGUMENT`.
- `mtu` must be one that `GetInfo` lists, which is 1500 only. A larger one has not been
  validated on this board, whose Ethernet controller takes frames of about 3980 bytes at
  most. On the default interface 9000 fails with `OUT_OF_RANGE`, and any other value
  with `NOT_FOUND`.
- `host_ip` is the IPv4 address of the host on the way to the board. A UDP socket that is
  connected to the board reports it as its local address. For a receive stream the host
  must be in the Ethernet network of the board, without a router between them.
- `samples_per_packet` counts the samples of all channels. `window` is the number of
  transmit packets that the host may keep outstanding: 1024 with the release bitstream.
  Receive streams report 1984, which a client does not need. With a bitstream that has
  two stream instances per direction it is 960 for both.

Before the first `StartStream`, the host sends one empty VITA packet from its data socket
to `data_port`. It tells the daemon where to send the stream:

- The packet is the 24-byte VITA header alone, with a packet size of 6 words, the stream
  id, the packet class of the format, and 0 for the packet count and the timestamp.
- `StartStream` waits up to 2 s for it and then fails with `ABORTED`. The packet can get
  lost, so send it again and repeat the call. Once it has arrived, the stream needs no
  other one, also after `StopStream`.
- The daemon ignores packets from another address than `host_ip`. It takes the port from
  the packet, so that may differ from `host_port`.
- Send transmit packets from the same socket. The board drops those from another address
  or port and does not count them.
- Receive packets come from the address of the board and from `data_port`. Ignore packets
  from anywhere else.

`at_ticks` starts a receive stream at that time, or at once if it has passed. Once
started, the stream goes on when the time is set back. Transmit packets carry their own
times, so `at_ticks` for a transmit stream fails with `INVALID_ARGUMENT`.

## Errors

A failed call returns a gRPC status with a message that states the cause:

| Status | Cause |
|---|---|
| `INVALID_ARGUMENT` | A malformed request, a change to the read-only FIR fields, a bad channel list, or `at_ticks` for a transmit stream |
| `NOT_FOUND` | An unknown stream, channel, antenna or MTU |
| `FAILED_PRECONDITION` | No open session, another session in control, a stream that is open or runs already, a rate that must be set again, or channel 1 above 15.36 MS/s |
| `OUT_OF_RANGE` | A value outside its range |
| `RESOURCE_EXHAUSTED` | Too many sessions |
| `UNAVAILABLE` | The transceiver refused, transmit is not calibrated, or a rate change failed before |
| `ABORTED` | A stream could not be opened, started or stopped |
