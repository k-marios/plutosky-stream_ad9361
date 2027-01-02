#!/usr/bin/env python3
"""A stand-in for the PlutoSky board, for testing programs without one.

Serves the gRPC control service in proto/plutosky/v1/control.proto and the
VITA profile in docs/wire-formats.md over loopback or any host interface.
Receive streams are fed from a generated tone or a sample file. Transmit
streams are checked for stream id, packet sequence, timestamp continuity and
end of burst, and the findings are available over the `TxReport` call, which a
board does not have.

    python3 tools/fake_daemon.py --max-pps 0

The tests of the SoapySDR module, of UHD and of the tools use it. A frequency,
rate, gain, channel, antenna or stream that a board with an AD9361 refuses its only
client, it refuses with the same gRPC status. With several clients it asks first
whether the radio is free, and only then looks at the values. Its link takes an MTU
of 9000 too.
"""

import argparse
import collections
import contextlib
import ipaddress
import json
import math
import queue
import os
import select
import socket
import struct
import sys
import threading
import time
import wave
from concurrent import futures

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli
import udp_socket
import vita

with cli.needs("the Python packages grpcio and protobuf"):
    import grpc

    import control

STATUS_PERIOD_S = 0.01
DEFAULT_STATUS_INTERVAL_MS = 10
# What the FPGA reads ahead of the packet it is playing.
TX_BUFFER_SAMPLES = 65536
TX_BUFFER_PACKETS = 128
# How long after a change of the clock the last report from before it arrives.
LATE_STATUS_DELAY_S = 0.005
MIN_STATUS_INTERVAL_MS = 1
MAX_STATUS_INTERVAL_MS = 1000
SESSION_POLL_S = 0.05
GRPC_WORKERS = 32
DEFAULT_CONTROL_PORT = 30000
DEFAULT_DISCOVERY_PORT = 30001
DEFAULT_RATE_HZ = 4915200.0
EXACT_RATE_STEP_HZ = 1000
# What the radio does without its rate filter, with which a board goes lower.
MIN_RATE_HZ = 520834
MAX_RATE_HZ = 30720000
# Above this radio rate only channel 0 runs.
TWO_CHANNEL_MAX_RATE_HZ = 15360000
MIN_FREQUENCY_HZ = 70000000
MAX_FREQUENCY_HZ = 6000000000
# The receive gain table goes by the frequency.
RX_GAIN_RANGES_DB = ((1300000000, (-1, 73)), (4000000000, (-3, 71)),
                     (MAX_FREQUENCY_HZ, (-10, 62)))
MIN_BANDWIDTH_HZ = 200000
MAX_BANDWIDTH_HZ = 56000000
MAX_PORT = 65535
# The rate filter's largest ratio and the fastest radio rate it runs at.
RATIO_MAX = 32
FILTER_MAX_RATE_HZ = 15360000
DEFAULT_WINDOW_PACKETS = 256
DEFAULT_MAX_PPS = 2000.0
DEFAULT_TONE_HZ = 100000.0
DEFAULT_TONE_AMPLITUDE = 0.5
# How long a data socket may stay empty before a closing stream stops reading it.
DATA_POLL_S = 0.05
# How long starting a stream waits for the host's first datagram.
HELLO_TIMEOUT_S = 2.0
DATA_SOCKET_BUFFER_BYTES = 8 << 20
# The board daemon answers a client's keepalive pings however often they come.
# Python's server ends the connection unless it is told to expect them.
SERVER_OPTIONS = (("grpc.http2.min_ping_interval_without_data_ms", 1000),
                  ("grpc.keepalive_permit_without_calls", 1),
                  # A second stand-in on the same port would share its connections.
                  ("grpc.so_reuseport", 0))
CLOSE_DRAIN_TIMEOUT_S = 5.0
# SO_TIMESTAMPNS on Linux: the kernel stamps each datagram with the realtime
# clock when it arrives, as a struct timespec of two native longs.
LINUX_SO_TIMESTAMPNS = 35
TIMESPEC = struct.Struct("@ll")
DEFAULT_CHANNELS = 2
STREAM_ID_BASE = 0x0000A000
ANTENNAS = {"rx": ["A_BALANCED"], "tx": ["A"]}
DEFAULT_FREQUENCY_HZ = 900e6
DEFAULT_BANDWIDTH_HZ = 4e6
DEFAULT_GAIN_DB = 30.0
DEFAULT_TX_GAIN_DB = 0.0
MAX_TX_GAIN_DB = 89.75
TX_GAIN_STEP_DB = 0.25
DEFAULT_TEMPERATURE_C = 41.5
DEFAULT_RSSI_DB = -62.0
GENERATOR_IDLE_SLEEP_S = 0.002


def log(enabled, message):
    if enabled:
        sys.stderr.write("fake_daemon: %s\n" % message)
        sys.stderr.flush()


def nearest(value):
    """The nearest whole number, and the one further from 0 of two as near."""
    return float(int(value + math.copysign(0.5, value)))


class SourceError(Exception):
    """A file that cannot be the source of the samples."""


class SampleSource:
    """Supplies complex samples in the 12-bit scale the wire formats use."""

    def __init__(self, path=None, tone_hz=DEFAULT_TONE_HZ, amplitude=DEFAULT_TONE_AMPLITUDE):
        self.tone_hz = tone_hz
        self.amplitude = amplitude
        self.samples = None
        if path is not None:
            self.samples = self._load(path)

    @classmethod
    def _load(cls, path):
        try:
            samples = cls._read(path)
        except EOFError:
            raise SourceError("%s: the file is cut short" % path) from None
        except (ArithmeticError, AttributeError, TypeError, ValueError, wave.Error) as error:
            raise SourceError("%s: %s" % (path, error)) from None
        if not samples:
            raise SourceError("%s: no samples" % path)
        return samples

    @staticmethod
    def _read(path):
        if path.endswith(".npy"):
            with cli.needs("the Python package numpy"):
                import numpy

            data = numpy.load(path)
            if data.dtype.kind == "c":
                scale = vita.SAMPLE_MAX
                return [(int(round(v.real * scale)), int(round(v.imag * scale))) for v in data]
            flat = data.reshape(-1, 2)
            return [(int(a), int(b)) for a, b in flat]
        if path.endswith(".wav"):
            with wave.open(path, "rb") as handle:
                if handle.getnchannels() != 2 or handle.getsampwidth() != 2:
                    raise ValueError("a wav source must be 16-bit stereo, I in left and Q in right")
                frames = handle.readframes(handle.getnframes())
            frames = frames[:len(frames) // 4 * 4]  # whole pairs of I and Q
            values = struct.unpack("<%dh" % (len(frames) // 2), frames)
            # The file is full-scale 16-bit, the wire is 12-bit.
            return [(values[n] >> 4, values[n + 1] >> 4) for n in range(0, len(values), 2)]
        raise ValueError("neither an .npy nor a .wav file")

    def block(self, first_tick, count, rate, channels):
        """Interleaved samples for `count` per-channel samples from first_tick."""
        out = []
        if self.samples is not None:
            total = len(self.samples)
            for n in range(count):
                value = self.samples[(first_tick + n) % total]
                for _ in range(channels):
                    out.append(value)
            return out

        step = 2.0 * math.pi * self.tone_hz / rate
        scale = self.amplitude * vita.SAMPLE_MAX
        for n in range(count):
            phase = step * (first_tick + n)
            i = int(round(math.cos(phase) * scale))
            q = int(round(math.sin(phase) * scale))
            for c in range(channels):
                # The second channel is inverted so a two-channel capture shows
                # which samples came from which channel.
                out.append((i, q) if c == 0 else (-i, -q))
        return out


class TxReport:
    def __init__(self):
        self.packets = 0
        self.samples = 0
        self.bursts = 0
        self.count_gaps = 0
        self.tick_gaps = 0
        self.late = 0
        self.bad_stream_id = 0
        self.bad_packet_class = 0
        self.decode_errors = 0
        self.first_ticks = None
        self.last_ticks = None
        self.end_of_burst_ticks = []
        self.unplayed = 0
        self.sample_checksum = 0
        self.hello_packets = 0
        self.after_burst = False

    def as_dict(self):
        return {
            "packets": self.packets,
            "samples": self.samples,
            "bursts": self.bursts,
            "count_gaps": self.count_gaps,
            "tick_gaps": self.tick_gaps,
            "late": self.late,
            "bad_stream_id": self.bad_stream_id,
            "bad_packet_class": self.bad_packet_class,
            "decode_errors": self.decode_errors,
            "first_ticks": self.first_ticks,
            "last_ticks": self.last_ticks,
            "end_of_burst_ticks": list(self.end_of_burst_ticks),
            "unplayed": self.unplayed,
            "sample_checksum": self.sample_checksum,
            "hello_packets": self.hello_packets,
        }


class Stream:
    def __init__(self, stream_id, direction, chans, fmt, mtu, host_ip, host_port, window):
        self.stream_id = stream_id
        self.direction = direction
        self.chans = list(chans)
        self.format = fmt
        self.mtu = mtu
        self.host_ip = host_ip
        self.host_port = host_port
        self.window = window
        self.samples_per_packet = vita.samples_per_packet(fmt, mtu, len(self.chans))
        self.elems_per_packet = self.samples_per_packet // len(self.chans)
        self.packet_class = vita.PACKET_CLASS_BY_FORMAT[fmt]

        self.socket = None
        self.data_port = 0
        self.peer = None
        self.greeted = threading.Event()
        self.owner = None

        self.running = threading.Event()
        self.closing = threading.Event()
        self.thread = None
        self.start_tick = None
        self.run_id = 0
        # When the run started, and whether it stopped on its own since.
        self.started_at = 0.0
        self.failed = False
        # RX: how far setting the clock has moved the timestamps of this run.
        self.clock_shift = 0
        # How often the clock was set, and the ticks before and after the last
        # time.
        self.clock_id = 0
        self.clock_step = (0, 0)

        self.produced = 0
        self.consumed = 0
        # TX: the tick after the last sample received, and the first tick and
        # end tick of each packet on time that has not played yet.
        self.frontier = 0
        self.playing = collections.deque()
        # TX: end tick, what consumed then reads and sample count of each packet
        # the FPGA has not read yet, and end tick and sample count of those in
        # its buffer.
        self.unread = collections.deque()
        self.buffered = collections.deque()
        # TX: whether the last packet on time left its burst open, and the first
        # tick of that burst.
        self.burst_open = False
        self.burst_start = 0
        # Set when a stop timed out. The stream must then be stopped again
        # before it can start.
        self.stopping = False
        # TX: the first tick the packet after the last one on time can start on.
        self.free_tick = 0
        self.late = 0
        self.underrun = 0
        # The tick up to which underrun has been counted.
        self.underrun_mark = 0
        self.overflow = 0
        self.gaps = 0
        self.packet_count = 0
        # RX: datagrams that --rx-leftover holds back.
        self.held_back = collections.deque()
        self.report = TxReport()
        self.lock = threading.Lock()


class Refusal(ValueError):
    """A request that the daemon refuses, with the status that it gives for it."""

    code = grpc.StatusCode.INVALID_ARGUMENT


class Busy(Refusal):
    """A request that fails because of what is running."""

    code = grpc.StatusCode.FAILED_PRECONDITION


class NotFound(Refusal):
    code = grpc.StatusCode.NOT_FOUND


class OutOfRange(Refusal):
    code = grpc.StatusCode.OUT_OF_RANGE


class RadioFailed(Refusal):
    code = grpc.StatusCode.UNAVAILABLE


class StreamFailed(Refusal):
    code = grpc.StatusCode.ABORTED


class Session:
    def __init__(self, session_id):
        self.session_id = session_id
        self.alive = True
        self.events = queue.Queue()
        self.interval_s = DEFAULT_STATUS_INTERVAL_MS / 1000.0
        self.last_status = 0.0


class FakeDaemon:
    def __init__(self, args):
        self.args = args
        self.verbose = args.verbose
        self.stop_timeout = args.stop_timeout_once
        self.stream_error = args.error_at_clock_change
        # Requests of each kind so far, and which of them to fail.
        self.requests = collections.Counter()
        self.refuse = set(args.refuse)
        self.lose_reply = set(args.lose_reply)
        self.delay_s = dict(args.delay)
        try:
            # The sockets for data and discovery are IPv4.
            self.bind = socket.gethostbyname(args.bind)
        except OSError as error:
            raise OSError("cannot listen on %s: %s" % (args.bind, error.strerror)) from None
        # Receive and transmit sample rates, and the rate the timebase counts at.
        self.rates = {"rx": int(args.rate), "tx": int(args.rate)}
        self.tick_rate = int(args.rate)
        self.settle_low_hz = args.settle_low
        # The rate a session asked for in each direction, one that a later request
        # for the other direction replaced, and that session.
        self.rate_set = {"rx": None, "tx": None}
        self.rate_replaced = {"rx": None, "tx": None}
        self.rate_session = None
        self.source = SampleSource(args.source, args.tone_hz, args.amplitude)

        self.lock = threading.Lock()
        self.streams = {}
        self.closed_reports = []
        self.next_stream_id = STREAM_ID_BASE
        self.sessions = {}
        self.next_session_id = int(time.time() * 1000)
        # Held during a request that changes something, and the session that
        # sent the last one.
        self.control = threading.Lock()
        self.owner = None
        self.stopping = threading.Event()

        # The ticks last set, and the host time that was at.
        self.clock = (0, time.monotonic())
        self.control_port = args.control_port
        self.discovery_port = args.discovery_port

        # Both channels of a direction share an LO and a filter setting.
        self.frequency = dict.fromkeys(("rx", "tx"), DEFAULT_FREQUENCY_HZ)
        self.bandwidth = dict.fromkeys(("rx", "tx"), DEFAULT_BANDWIDTH_HZ)
        self.gain = {"rx": {}, "tx": {}}
        self.gain_mode = {"rx": {}, "tx": {}}
        self.antenna = {"rx": {}, "tx": {}}
        for direction in ("rx", "tx"):
            for chan in range(args.channels):
                self.gain[direction][chan] = (DEFAULT_TX_GAIN_DB if direction == "tx"
                                              else DEFAULT_GAIN_DB)
                self.gain_mode[direction][chan] = ("manual" if direction == "tx"
                                                   else "slow_attack")
                self.antenna[direction][chan] = ANTENNAS[direction][0]

    # Hardware time

    def ticks(self):
        base, since = self.clock
        return base + int((time.monotonic() - since) * self.tick_rate)

    def set_ticks(self, ticks):
        self.clock = (int(ticks), time.monotonic())

    # Control service

    def op_get_info(self, client, request):
        return {
            "serial": self.args.serial,
            "version": "fake",
            "chip": "ad9361",
            "channels": self.args.channels,
            "min_rate_hz": MIN_RATE_HZ,
            "max_rate_hz": MAX_RATE_HZ,
            "min_frequency_hz": MIN_FREQUENCY_HZ,
            "max_frequency_hz": MAX_FREQUENCY_HZ,
            "min_bandwidth_hz": MIN_BANDWIDTH_HZ,
            "max_bandwidth_hz": MAX_BANDWIDTH_HZ,
            "tx_calibrated": True,
            "formats": list(vita.FORMATS),
            "mtus": [1500, 9000],
        }

    def channel(self, request):
        """The direction and channel that a request is for."""
        if request["dir"] not in ("rx", "tx"):
            raise Refusal("`dir` must be DIRECTION_RX or DIRECTION_TX")
        chan = int(request["chan"])
        if chan >= self.args.channels:
            raise NotFound("no channel %d: the board has %d" % (chan, self.args.channels))
        return request["dir"], chan

    def op_set_frequency(self, client, request):
        direction, _ = self.channel(request)
        hz = float(request["hz"])
        if not MIN_FREQUENCY_HZ <= hz <= MAX_FREQUENCY_HZ:
            raise OutOfRange("frequency %.0f Hz is out of range" % hz)
        self.frequency[direction] = hz
        return {"hz": hz}

    def op_get_frequency(self, client, request):
        direction, _ = self.channel(request)
        return {"hz": self.frequency[direction]}

    def ticks_per_sample(self, direction):
        return self.tick_rate // self.rates[direction]

    @staticmethod
    def radio_rate(rx_hz, tx_hz):
        """The slowest radio rate that is a whole multiple of both, or None."""
        common = math.lcm(rx_hz, tx_hz)
        radio = common * max(1, -(-MIN_RATE_HZ // common))
        filtered = radio != rx_hz or radio != tx_hz
        if radio // rx_hz > RATIO_MAX or radio // tx_hz > RATIO_MAX:
            return None
        if filtered and radio > FILTER_MAX_RATE_HZ:
            return None
        return radio

    def settled(self, hz):
        """The rate the part reports for a request."""
        return hz if hz % EXACT_RATE_STEP_HZ == 0 else hz - self.settle_low_hz

    def sample_rate_reply(self, direction=None):
        return {
            "hz": self.settled(self.rates["tx" if direction == "tx" else "rx"]),
            "rx_hz": self.settled(self.rates["rx"]),
            "tx_hz": self.settled(self.rates["tx"]),
            "tick_rate_hz": self.settled(self.tick_rate),
            "rx_ticks_per_sample": self.ticks_per_sample("rx"),
            "tx_ticks_per_sample": self.ticks_per_sample("tx"),
        }

    def op_set_sample_rate(self, client, request):
        hz = int(float(request["hz"]))
        if not MIN_RATE_HZ <= hz <= MAX_RATE_HZ:
            raise OutOfRange("sample rate %d Hz is out of range" % hz)
        if self.rate_session is not client:
            self.rate_session = client
            self.rate_set = {"rx": None, "tx": None}
            self.rate_replaced = {"rx": None, "tx": None}
        direction = request.get("dir")
        if direction not in ("rx", "tx"):
            direction = None
        with self.lock:
            running = any(s.running.is_set() for s in self.streams.values())
        if running:
            directions = ("rx", "tx") if direction is None else (direction,)
            if any(hz not in (self.rates[each], self.settled(self.rates[each]))
                   for each in directions):
                raise Busy("the sample rate cannot change while a stream is active")
            for each in directions:
                self.rate_set[each] = self.rates[each]
                self.rate_replaced[each] = None
            return self.sample_rate_reply(direction)
        pair = {"rx": hz, "tx": hz}
        if direction is None:
            self.rate_set = {"rx": hz, "tx": hz}
            self.rate_replaced = {"rx": None, "tx": None}
        else:
            other = "tx" if direction == "rx" else "rx"
            asked = self.rate_set[other]
            if asked is not None:
                pair[other] = asked
                self.rate_replaced[other] = None
                if self.radio_rate(pair["rx"], pair["tx"]) is None:
                    self.rate_replaced[other] = asked
                    pair[other] = hz
            self.rate_set[direction] = hz
            self.rate_replaced[direction] = None
        radio = self.radio_rate(pair["rx"], pair["tx"])
        if radio is None:
            raise OutOfRange("sample rate %d Hz is out of range" % hz)
        ticks = self.ticks()
        self.send_status_late(ticks)
        seconds = ticks / self.tick_rate
        self.rates = pair
        self.tick_rate = radio
        self.set_ticks(int(seconds * radio))
        return self.sample_rate_reply(direction)

    def op_get_sample_rate(self, client, request):
        return self.sample_rate_reply()

    def check_rate_request(self, client, direction):
        replaced = self.rate_replaced[direction]
        if replaced is not None and self.rate_session is client:
            raise Busy(
                "the %s rate %d Hz has no common radio rate with the other direction and "
                "was replaced by %d Hz: set the %s rate again"
                % (direction, replaced, self.rates[direction], direction))

    def op_set_bandwidth(self, client, request):
        direction, _ = self.channel(request)
        hz = float(request["hz"])
        if not MIN_BANDWIDTH_HZ <= hz <= MAX_BANDWIDTH_HZ:
            raise OutOfRange("bandwidth %.0f Hz is out of range" % hz)
        self.bandwidth[direction] = hz
        return {"hz": hz}

    def op_get_bandwidth(self, client, request):
        direction, _ = self.channel(request)
        return {"hz": self.bandwidth[direction]}

    def op_set_gain(self, client, request):
        direction, chan = self.channel(request)
        gain = float(request["db"])
        if direction == "tx":
            if not math.isfinite(gain) or not 0 <= gain <= MAX_TX_GAIN_DB:
                raise OutOfRange("TX gain must be between 0 and 89.75 dB")
            gain = nearest(gain / TX_GAIN_STEP_DB) * TX_GAIN_STEP_DB
        elif self.gain_mode[direction][chan] != "manual":
            # The board leaves the gain to its automatic control while that runs.
            gain = self.gain[direction][chan]
        else:
            low, high = next(gains for top, gains in RX_GAIN_RANGES_DB
                             if self.frequency["rx"] <= top)
            gain = 0.0 if math.isnan(gain) else nearest(min(max(gain, low), high))
        self.gain[direction][chan] = gain
        return {"db": gain}

    def op_get_gain(self, client, request):
        direction, chan = self.channel(request)
        return {"db": self.gain[direction][chan]}

    def op_set_gain_mode(self, client, request):
        mode = request["mode"]
        if mode not in ("manual", "slow_attack", "fast_attack"):
            raise Refusal("unknown gain mode " + str(mode))
        direction, chan = self.channel(request)
        if direction == "tx":
            raise RadioFailed("the transmit path has no automatic gain control")
        self.gain_mode[direction][chan] = mode
        return {"mode": mode}

    def op_get_gain_mode(self, client, request):
        direction, chan = self.channel(request)
        return {"mode": self.gain_mode[direction][chan]}

    def op_list_antennas(self, client, request):
        return {"names": ANTENNAS[request["dir"]]}

    def op_set_antenna(self, client, request):
        direction, chan = self.channel(request)
        name = request["name"]
        known = [antenna for antenna in ANTENNAS[direction] if antenna.lower() == name.lower()]
        if not known:
            raise NotFound("unknown antenna " + name)
        self.antenna[direction][chan] = known[0]
        return {"name": known[0]}

    def op_set_loopback(self, client, request):
        return {"on": request["on"]}

    def op_get_hardware_time(self, client, request):
        return {"ticks": self.ticks()}

    def op_set_hardware_time(self, client, request):
        with self.lock:
            streams = list(self.streams.values())
        # Only packets still queued keep the times of the old clock. Those the
        # new time has passed are late.
        new_ticks = int(request["ticks"])
        self.send_status_late(self.ticks())
        with contextlib.ExitStack() as locks:
            for stream in streams:
                locks.enter_context(stream.lock)
            ticks = self.ticks()
            self.set_ticks(new_ticks)
            for stream in streams:
                self.change_clock(stream, ticks, new_ticks)
        return {"ticks": self.ticks()}

    def change_clock(self, stream, ticks, new_ticks):
        """Carries what a transmit stream has queued over to a new time, and lets
        a receive start that the new time has passed begin at once. Called with
        its lock held."""
        if stream.start_tick is not None and stream.start_tick <= max(ticks, new_ticks):
            stream.start_tick = new_ticks
        stream.clock_id += 1
        stream.clock_step = (ticks, new_ticks)
        stream.clock_shift += new_ticks - ticks
        self.read_ahead(stream, ticks)
        self.count_underrun(stream, ticks)
        stream.underrun_mark = 0
        # The packet being played goes on. Those behind it keep their timestamps.
        ahead = [packet for packet in stream.playing if packet[0] > ticks]
        kept = [packet for packet in ahead if packet[0] >= new_ticks]
        stream.late += len(ahead) - len(kept)
        stream.report.late += len(ahead) - len(kept)
        shift = new_ticks - ticks
        current = [(first + shift, end + shift) for first, end in stream.playing
                   if first <= ticks < end]
        stream.playing = collections.deque(current + kept)
        if not kept:
            # A burst that has not started when its packets are dropped as late
            # does not start.
            if stream.burst_start > ticks:
                stream.burst_open = False
            stream.free_tick = stream.frontier = current[0][1] if current else new_ticks

    def op_get_sensors(self, client, request):
        with self.lock:
            tx_rf_enabled = any(stream.direction == "tx" and stream.running.is_set()
                                for stream in self.streams.values())
        return {
            "temperature_c": DEFAULT_TEMPERATURE_C,
            "rssi_dbfs": [DEFAULT_RSSI_DB] * self.args.channels,
            "rx_lo_locked": True,
            "tx_lo_locked": True,
            "tx_rf_enabled": tx_rf_enabled,
        }

    def check_active_channels(self, chans):
        """Refuses a channel that exists but is off at the present rate."""
        if self.tick_rate <= TWO_CHANNEL_MAX_RATE_HZ:
            return
        off = [chan for chan in chans if 0 < chan < self.args.channels]
        if off:
            raise Busy("channel %d is off at this sample rate: above %d Hz only channel 0 runs"
                       % (off[0], TWO_CHANNEL_MAX_RATE_HZ))

    def op_open_stream(self, client, request):
        direction = request["dir"]
        if direction not in ("rx", "tx"):
            raise Refusal("unknown direction " + str(direction))
        fmt = request["format"]
        mtu = int(request["mtu"])
        if fmt not in vita.FORMATS:
            raise Refusal("unknown wire format " + str(fmt))
        if mtu not in (1500, 9000):
            raise NotFound("unsupported mtu " + str(mtu))
        host_ip = str(ipaddress.IPv4Address(request.get("host_ip", "")))
        host_port = int(request.get("host_port", 0))
        if host_port > MAX_PORT:
            raise Refusal("%d is no UDP port" % host_port)
        chans = [int(chan) for chan in request.get("chans", [])]
        if not chans:
            raise Refusal("a stream must carry at least one channel")
        for chan in chans:
            self.channel({"dir": direction, "chan": chan})
        if chans != sorted(set(chans)):
            raise Refusal("the channels of a stream must be in ascending order, each of "
                          "them once")
        self.check_active_channels(chans)
        self.check_rate_request(client, direction)

        with self.lock:
            # The board's kernel pump runs one stream in each direction.
            for stream in self.streams.values():
                if stream.direction == direction:
                    raise Busy("the board runs one %s stream at a time and stream %d is "
                               "already open: close it first" % (direction, stream.stream_id))
            stream_id = self.next_stream_id
            self.next_stream_id += 1

        stream = Stream(stream_id, direction, chans, fmt, mtu, host_ip, host_port,
                        self.args.window)
        stream.owner = client
        stream.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        granted = udp_socket.enlarge_receive_buffer(stream.socket, DATA_SOCKET_BUFFER_BYTES)
        stream.socket.bind((self.bind, 0))
        stream.data_port = stream.socket.getsockname()[1]
        log(self.verbose, "stream %d data port %d receive buffer %d bytes"
            % (stream_id, stream.data_port, granted))
        with self.lock:
            self.streams[stream_id] = stream

        stream.thread = threading.Thread(target=self.data_loop, args=(stream,), daemon=True)
        stream.thread.start()

        log(self.verbose, "open_stream %d %s %s chans=%s mtu=%d spp=%d port=%d"
            % (stream_id, direction, fmt, ",".join(map(str, stream.chans)), mtu,
               stream.samples_per_packet, stream.data_port))

        return {
            "stream_id": stream_id,
            "data_port": stream.data_port,
            "samples_per_packet": self.args.samples_per_packet or stream.samples_per_packet,
            "window": stream.window,
        }

    def op_start_stream(self, client, request):
        stream = self.stream_of(request)
        at_ticks = request.get("at_ticks")
        if stream.direction == "tx" and at_ticks is not None:
            raise Refusal("`at_ticks` is for receive streams: each transmit packet carries "
                          "its own time")
        self.check_active_channels(stream.chans)
        self.check_rate_request(client, stream.direction)
        if stream.running.is_set() or stream.stopping:
            raise Busy("stream %d is already running" % stream.stream_id)
        if not stream.greeted.wait(HELLO_TIMEOUT_S):
            raise StreamFailed("no hello packet from %s on port %d"
                               % (stream.host_ip, stream.data_port))
        # At once if that has passed.
        stream.start_tick = max(int(at_ticks or 0), self.ticks())
        # The board's counters start from zero with every run.
        with stream.lock:
            stream.produced = 0
            stream.consumed = 0
            stream.frontier = 0
            stream.playing.clear()
            stream.unread.clear()
            stream.buffered.clear()
            stream.free_tick = 0
            stream.burst_open = False
            stream.late = 0
            stream.underrun = 0
            stream.underrun_mark = 0
            stream.overflow = 0
            stream.gaps = 0
            stream.run_id += 1
            stream.started_at = time.monotonic()
            stream.failed = False
            stream.clock_shift = 0
            stream.running.set()
        if stream.direction == "rx":
            generator = threading.Thread(target=self.generate, args=(stream, stream.run_id),
                                         daemon=True)
            generator.start()
        log(self.verbose, "start_stream %d at %d" % (stream.stream_id, stream.start_tick))
        return {}

    def op_stop_stream(self, client, request):
        stream = self.stream_of(request)
        with stream.lock:
            if not stream.running.is_set() and not stream.stopping:
                raise StreamFailed("stream %d is not running" % stream.stream_id)
            self.discard_queue(stream)
            stream.stopping = self.stop_timeout
        log(self.verbose, "stop_stream %d" % stream.stream_id)
        if stream.stopping:
            self.stop_timeout = False
            raise StreamFailed("stopping stream %d timed out" % stream.stream_id)
        return {}

    def discard_queue(self, stream):
        """Stops the stream, which discards the packets that have not played yet.
        Called with its lock held."""
        ticks = self.ticks()
        stream.report.unplayed += sum(end > ticks for _, end in stream.playing)
        stream.playing.clear()
        stream.unread.clear()
        stream.buffered.clear()
        stream.burst_open = False
        stream.running.clear()

    def op_close_stream(self, client, request):
        stream = self.stream_of(request)
        with stream.lock:
            self.discard_queue(stream)
        stream.closing.set()
        # The checker can trail the host, so the report waits for it to read
        # what the host sent before the close.
        if stream.thread is not None and stream.thread is not threading.current_thread():
            stream.thread.join(CLOSE_DRAIN_TIMEOUT_S)
        with stream.lock:
            report = stream.report.as_dict()
        report["stream_id"] = stream.stream_id
        report["dir"] = stream.direction
        report["socket_drops"] = udp_socket.receive_drops(stream.socket)
        with self.lock:
            self.streams.pop(stream.stream_id, None)
            self.closed_reports.append(report)
        stream.socket.close()
        log(self.verbose, "close_stream %d" % stream.stream_id)
        return {}

    def op_tx_report(self, client, request):
        """Fake-only: what the transmit checker saw, open or already closed."""
        stream_id = request.get("stream_id")
        with self.lock:
            streams = list(self.streams.values())
            closed = list(self.closed_reports)

        for stream in streams:
            if stream_id is not None and stream.stream_id != int(stream_id):
                continue
            if stream_id is None and stream.direction != "tx":
                continue
            with stream.lock:
                report = stream.report.as_dict()
            report["stream_id"] = stream.stream_id
            report["dir"] = stream.direction
            report["socket_drops"] = udp_socket.receive_drops(stream.socket)
            return report

        for report in reversed(closed):
            if stream_id is not None and report["stream_id"] != int(stream_id):
                continue
            if stream_id is None and report["dir"] != "tx":
                continue
            return report
        return {}

    def stream_of(self, request):
        with self.lock:
            stream = self.streams.get(int(request["stream_id"]))
        if stream is None:
            raise NotFound("unknown stream " + str(request.get("stream_id")))
        return stream

    # Data plane

    def arrival_ticks(self, ancdata):
        """The timebase when the datagram reached the socket, or now when the
        kernel did not stamp it."""
        now_ticks = self.ticks()
        for level, kind, data in ancdata:
            if level == socket.SOL_SOCKET and kind == LINUX_SO_TIMESTAMPNS \
                    and len(data) >= TIMESPEC.size:
                seconds, nanoseconds = TIMESPEC.unpack_from(data)
                age = max(0.0, time.time() - (seconds + nanoseconds / 1e9))
                return now_ticks - int(age * self.tick_rate)
        return now_ticks

    def data_loop(self, stream):
        """Reads the stream's data socket and hands each datagram to a checker
        thread. Reading does nothing else, so a checker slowed by a loaded host
        does not leave datagrams for the kernel to drop when the socket buffer
        fills, which a tail of lost packets would not show as a count gap."""
        # Lateness is judged when a packet arrives, as the board does, not when
        # the checker gets to it.
        ancillary = 0
        if sys.platform.startswith("linux"):
            try:
                stream.socket.setsockopt(socket.SOL_SOCKET, LINUX_SO_TIMESTAMPNS, 1)
                ancillary = socket.CMSG_SPACE(TIMESPEC.size)
            except OSError:
                pass
        received = queue.SimpleQueue()
        checker = threading.Thread(target=self.check_loop, args=(stream, received),
                                   daemon=True)
        checker.start()
        try:
            while True:
                try:
                    ready, _, _ = select.select([stream.socket], [], [], DATA_POLL_S)
                except (OSError, ValueError):
                    break
                if not ready:
                    if stream.closing.is_set():
                        break
                    continue
                try:
                    datagram, ancdata, _, peer = stream.socket.recvmsg(
                        vita.payload_capacity(9000) + 64, ancillary)
                except OSError:
                    break
                if datagram:
                    run_id = stream.run_id if stream.running.is_set() else None
                    clock_id = stream.clock_id
                    received.put((datagram, self.arrival_ticks(ancdata), run_id, clock_id, peer))
        finally:
            received.put(None)
            checker.join()

    def check_loop(self, stream, received):
        while True:
            item = received.get()
            if item is None:
                return
            datagram, arrival, run_id, clock_id, peer = item
            try:
                packet = vita.parse_packet(datagram)
            except vita.VitaError:
                with stream.lock:
                    stream.report.decode_errors += 1
                continue

            if packet["stream_id"] != stream.stream_id:
                with stream.lock:
                    stream.report.bad_stream_id += 1
                continue

            # The first datagram has no samples. It teaches the host address before
            # the packetizer header template is built. An empty packet with the
            # end-of-burst trailer is not a hello: it ends a transmit burst.
            if not packet["payload"] and not packet["end_of_burst"]:
                # Only the host that the stream was opened for chooses where its
                # packets go.
                if peer[0] != stream.host_ip:
                    log(self.verbose, "stream %d ignored a hello from %s, it is for %s"
                        % (stream.stream_id, peer[0], stream.host_ip))
                    continue
                with stream.lock:
                    stream.report.hello_packets += 1
                # The first hello counts, for as long as the stream is open.
                if not stream.greeted.is_set():
                    stream.peer = peer
                    log(self.verbose, "stream %d learned host %s:%d"
                        % (stream.stream_id, peer[0], peer[1]))
                    stream.greeted.set()
                continue

            if stream.direction == "rx":
                continue
            self.check_tx_packet(stream, packet, arrival, run_id, clock_id)

    def check_tx_packet(self, stream, packet, arrival_ticks, run_id, clock_id):
        channels = max(1, len(stream.chans))
        with stream.lock:
            report = stream.report
            if packet["packet_class"] != stream.packet_class:
                report.bad_packet_class += 1
                return

            samples = vita.samples_in_payload(stream.format, len(packet["payload"]))
            try:
                decoded = vita.unpack(stream.format, packet["payload"], samples)
            except vita.VitaError:
                report.decode_errors += 1
                return

            if report.packets:
                if vita.count_gap(stream.packet_count, packet["count"]):
                    report.count_gaps += 1
                    stream.gaps += 1
                # A jump in sample counts after an end of burst starts the next
                # burst. Anywhere else it is a hole the PL would fill with zeros.
                if packet["ticks"] != report.last_ticks and not report.after_burst:
                    report.tick_gaps += 1
            else:
                report.first_ticks = packet["ticks"]

            stream.packet_count = packet["count"]
            report.packets += 1
            report.samples += samples
            elems = samples // channels
            report.last_ticks = packet["ticks"] + elems * self.ticks_per_sample("tx")
            for i, q in decoded:
                report.sample_checksum = (report.sample_checksum * 31 + (i & 0xFFFF)) & 0xFFFFFFFF
                report.sample_checksum = (report.sample_checksum * 31 + (q & 0xFFFF)) & 0xFFFFFFFF

            report.after_burst = packet["end_of_burst"]
            if packet["end_of_burst"]:
                report.bursts += 1
                report.end_of_burst_ticks.append(report.last_ticks)

            # The board discards what arrives while the stream is stopped. This
            # thread can trail a stop and restart, so it goes by the run the
            # packet arrived in.
            if run_id != stream.run_id:
                report.unplayed += 1
                return
            if not stream.failed:
                stream.produced += 1

            # The clock may have been set since the packet arrived. It then
            # played before that, or the new time may have passed it.
            passed = False
            if clock_id != stream.clock_id:
                before, after = stream.clock_step
                if packet["ticks"] <= before:
                    stream.consumed = max(stream.consumed, packet["ticks"] + samples)
                    return
                passed = before < packet["ticks"] < after

            # The board plays its queue in order, so a packet is also late when
            # it starts before everything queued ahead of it has played.
            earliest = arrival_ticks + self.args.tx_latency * self.tick_rate / 1000
            if passed or packet["ticks"] < max(earliest, stream.free_tick):
                report.late += 1
                stream.late += 1
                stream.unread.append((packet["ticks"], packet["ticks"] + samples, 0))
                # It still ends the burst.
                if packet["end_of_burst"]:
                    stream.burst_open = False
                return

            # A packet without samples still takes the sample period it is
            # stamped with.
            stream.free_tick = report.last_ticks
            if elems == 0:
                stream.free_tick += self.ticks_per_sample("tx")
            if not stream.running.is_set() or stream.failed:
                report.unplayed += 1
                return

            # The board frees the slot once the packet is in its sample buffer,
            # long before it plays. It then reports the packet's timestamp plus
            # the samples of all its channels.
            stream.frontier = max(stream.frontier, report.last_ticks)
            if not stream.burst_open:
                stream.burst_start = packet["ticks"]
            stream.burst_open = not packet["end_of_burst"]
            stream.playing.append((packet["ticks"], report.last_ticks))
            stream.unread.append((report.last_ticks, packet["ticks"] + samples, samples))

    def generate(self, stream, run_id):
        channels = max(1, len(stream.chans))
        elems = stream.elems_per_packet
        rate = self.rates["rx"]
        ticks_per_sample = self.ticks_per_sample("rx")
        packets_per_second = rate / max(1, elems)
        if self.args.max_pps > 0:
            packets_per_second = min(packets_per_second, self.args.max_pps)
        period = 1.0 / packets_per_second

        tick = stream.start_tick
        count = 0
        sent = 0
        next_send = time.monotonic()
        while stream.held_back:
            stream.socket.sendto(stream.held_back.popleft(), stream.peer)

        # A stop and a quick restart must not leave the old run's generator
        # sending alongside the new one.
        while (stream.running.is_set() and not stream.closing.is_set()
               and not stream.failed and stream.run_id == run_id):
            if stream.peer is None:
                time.sleep(GENERATOR_IDLE_SLEEP_S)
                next_send = time.monotonic()
                continue
            # A timed start holds the first packet until the timebase gets there,
            # as the packetizer's armed start does.
            if sent == 0:
                with stream.lock:
                    waits = self.ticks() < stream.start_tick
                    tick = stream.start_tick
                    stream.clock_shift = 0
                if waits:
                    time.sleep(GENERATOR_IDLE_SLEEP_S)
                    next_send = time.monotonic()
                    continue

            now = time.monotonic()
            if now < next_send:
                time.sleep(min(GENERATOR_IDLE_SLEEP_S, next_send - now))
                continue
            next_send += period

            samples = self.source.block(tick // ticks_per_sample, elems, rate, channels)
            payload = vita.pack(stream.format, samples)
            datagram = vita.build_packet(stream.stream_id, stream.packet_class, count,
                                         tick + stream.clock_shift, payload)
            stream.held_back.append(datagram)
            try:
                if len(stream.held_back) > self.args.rx_leftover:
                    stream.socket.sendto(stream.held_back.popleft(), stream.peer)
            except OSError:
                break

            with stream.lock:
                stream.produced += 1
                stream.consumed += 1
            count = (count + 1) % vita.PACKET_COUNT_MODULUS
            tick += elems * ticks_per_sample
            sent += 1
            # The board drops samples when it has no room for them, which shows
            # in the timestamps and not in the packet count.
            hole_after, _, hole_packets = self.args.rx_hole.partition(":")
            if hole_after and sent == int(hole_after):
                tick += int(hole_packets) * elems * ticks_per_sample
            if self.args.rx_packets and sent >= self.args.rx_packets:
                break

        log(self.verbose, "generator for stream %d sent %d packets" % (stream.stream_id, sent))

    # Events

    def status_loop(self):
        while not self.stopping.is_set():
            time.sleep(STATUS_PERIOD_S)
            now = time.monotonic()
            with self.lock:
                streams = list(self.streams.values())
                sessions = list(self.sessions.values())
            ticks = self.ticks()
            for session in sessions:
                if not session.alive or now - session.last_status < session.interval_s:
                    continue
                event = self.status_event(session, streams, ticks)
                if event is None:
                    continue
                session.last_status = now
                stopped = any(status.error for status in event.status.streams)
                session.events.put(
                    (now + (self.args.report_delay / 1000.0 if stopped else 0.0), event))

    def status_event(self, session, streams, ticks):
        owned = [stream for stream in streams if stream.owner is session]
        if not owned:
            return None
        statuses = [self.stream_status(stream, ticks) for stream in owned]
        return control.from_dict(
            "SessionEvent", {"status": {"ticks": ticks, "streams": statuses}})

    def send_status_late(self, ticks):
        """Reports the status as it is now, but only after the clock has changed.
        On the board such a report can cross the answer to the change. Here it
        does so every time, and later reports wait behind it."""
        with self.lock:
            streams = list(self.streams.values())
            sessions = list(self.sessions.values())
        for session in sessions:
            event = self.status_event(session, streams, ticks)
            if event is None:
                continue
            if self.stream_error:
                self.stream_error = False
                for status in event.status.streams:
                    status.error = "injected error"
            session.events.put((time.monotonic() + LATE_STATUS_DELAY_S, event))

    def count_underrun(self, stream, ticks):
        """Counts, like the PL, every sample period an open burst had nothing to
        send."""
        frontier = max(stream.frontier, stream.underrun_mark)
        if stream.running.is_set() and stream.burst_open and ticks > frontier:
            stream.underrun += (ticks - frontier) // self.ticks_per_sample("tx")
            stream.underrun_mark = ticks

    @staticmethod
    def read_ahead(stream, ticks):
        """Counts each transmit packet as consumed that has played, was late, or
        fits the sample buffer behind those that have not played yet."""
        while stream.buffered and stream.buffered[0][0] <= ticks:
            stream.buffered.popleft()
        held = sum(samples for _, samples in stream.buffered)
        while stream.unread:
            end, consumed, samples = stream.unread[0]
            if end > ticks:
                if (held + samples > TX_BUFFER_SAMPLES
                        or len(stream.buffered) >= TX_BUFFER_PACKETS):
                    break
                stream.buffered.append((end, samples))
                held += samples
            stream.unread.popleft()
            stream.consumed = max(stream.consumed, consumed)

    def stream_status(self, stream, ticks):
        with stream.lock:
            if stream.direction == "tx":
                while stream.playing and stream.playing[0][1] <= ticks:
                    stream.playing.popleft()
                self.read_ahead(stream, ticks)
                self.count_underrun(stream, ticks)
            consumed = stream.consumed
            status = {
                "stream_id": stream.stream_id,
                "produced": stream.produced,
                "consumed": consumed,
                "late": stream.late,
                "underrun": stream.underrun,
                "overflow": stream.overflow,
                "gaps": stream.gaps,
            }
            ran_s = time.monotonic() - stream.started_at
            if (self.args.fail_after and stream.run_id == 1 and stream.running.is_set()
                    and not stream.failed and ran_s >= self.args.fail_after / 1000.0):
                stream.failed = True
                status["error"] = "the stream pump stopped"
            return status

    # Servers

    def discovery_loop(self, sock):
        reply = control.from_dict("DiscoveryReply", {
            "name": self.args.name,
            "serial": self.args.serial,
            "version": "fake",
            "control_port": self.control_port,
            "mac": self.args.mac,
        }).SerializeToString()
        while not self.stopping.is_set():
            try:
                datagram, peer = sock.recvfrom(1024)
            except OSError:
                break
            if datagram.strip() == vita_probe():
                sock.sendto(reply, peer)
                log(self.verbose, "discovery probe from %s:%d" % peer)

    def unary(self, op, request, context):
        _, _, reply_name, needs_session = control.RPCS[op]
        session = None
        if needs_session:
            session_id = dict(context.invocation_metadata()).get(control.SESSION_METADATA_KEY)
            if session_id is not None and not session_id.isdecimal():
                context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                              "`%s` is not a session id" % control.SESSION_METADATA_KEY)
            with self.lock:
                session = self.sessions.get(session_id)
            if session is None:
                context.abort(grpc.StatusCode.FAILED_PRECONDITION,
                              "this call needs `%s` metadata from an open Session"
                              % control.SESSION_METADATA_KEY)
        self.requests[op] += 1
        number = (op, self.requests[op])
        if number in self.refuse:
            context.abort(grpc.StatusCode.UNAVAILABLE, "injected failure")
        try:
            with self.control if needs_session else contextlib.nullcontext():
                if needs_session:
                    self.claim_control(session, op)
                if op in self.delay_s:
                    log(self.verbose, "holding a request")
                    time.sleep(self.delay_s[op])
                result = getattr(self, "op_" + op)(session, control.to_dict(request))
        except (ValueError, KeyError) as error:
            log(self.verbose, "error on %s: %s" % (op, error))
            context.abort(getattr(error, "code", Refusal.code), str(error))
        if number in self.lose_reply:
            context.abort(grpc.StatusCode.UNAVAILABLE, "injected failure")
        return control.from_dict(reply_name, result)

    def claim_control(self, session, op):
        """Hands the radio to the session, as the board daemon does. That closes the
        streams of the session before, and fails while one of them runs. A request
        for a stream does not take control, since only its owner has streams."""
        if self.owner is session:
            return
        with self.lock:
            streams = list(self.streams.values())
        if any(stream.running.is_set() for stream in streams):
            raise Busy("the radio is in use by another session")
        if op in ("start_stream", "stop_stream", "close_stream"):
            raise NotFound("the session has no streams")
        for stream in streams:
            self.op_close_stream(session, {"stream_id": stream.stream_id})
        self.owner = session

    def tx_report(self, request, context):
        return self.op_tx_report(None, request or {})

    def session(self, commands, context):
        try:
            first = next(commands)
        except StopIteration:
            return
        if first.WhichOneof("command") != "start":
            context.abort(grpc.StatusCode.INVALID_ARGUMENT,
                          "the first Session message must be SessionStart")
        with self.lock:
            self.next_session_id += 1
            session = Session(str(self.next_session_id))
            self.sessions[session.session_id] = session
        log(self.verbose, "session %s opened by %s" % (session.session_id, first.start.client))

        def read_commands():
            try:
                for command in commands:
                    if command.WhichOneof("command") == "set_status_interval":
                        interval_ms = command.set_status_interval.interval_ms
                        if not MIN_STATUS_INTERVAL_MS <= interval_ms <= MAX_STATUS_INTERVAL_MS:
                            session.events.put((0.0, grpc.StatusCode.OUT_OF_RANGE))
                            break
                        session.interval_s = interval_ms / 1000.0
            except grpc.RpcError:
                pass
            session.alive = False

        threading.Thread(target=read_commands, daemon=True).start()
        try:
            yield control.from_dict("SessionEvent", {"opened": {
                "session_id": session.session_id,
                "status_interval_ms": DEFAULT_STATUS_INTERVAL_MS}})
            while session.alive and context.is_active() and not self.stopping.is_set():
                try:
                    due, event = session.events.get(timeout=SESSION_POLL_S)
                except queue.Empty:
                    continue
                time.sleep(max(0.0, due - time.monotonic()))
                if isinstance(event, grpc.StatusCode):
                    context.abort(event, "status interval is outside %d..=%d ms"
                                  % (MIN_STATUS_INTERVAL_MS, MAX_STATUS_INTERVAL_MS))
                yield event
        finally:
            session.alive = False
            with self.control:
                with self.lock:
                    self.sessions.pop(session.session_id, None)
                    owned = [s for s in self.streams.values() if s.owner is session]
                # The board daemon closes a session's streams when it ends.
                for stream in owned:
                    self.op_close_stream(session, {"stream_id": stream.stream_id})
                if self.owner is session:
                    self.owner = None
            log(self.verbose, "session %s closed" % session.session_id)

    def handler(self):
        daemon = self
        serialize = lambda message: message.SerializeToString()  # noqa: E731
        handlers = {
            control.method("Session"): grpc.stream_stream_rpc_method_handler(
                self.session,
                request_deserializer=control.MESSAGES["SessionCommand"].FromString,
                response_serializer=serialize),
            control.FAKE_TX_REPORT_METHOD: grpc.unary_unary_rpc_method_handler(
                self.tx_report,
                request_deserializer=lambda data: json.loads(data or b"{}"),
                response_serializer=lambda value: json.dumps(value).encode("utf-8")),
        }
        for op, (rpc, request_name, _, _) in control.RPCS.items():
            handlers[control.method(rpc)] = grpc.unary_unary_rpc_method_handler(
                lambda request, context, op=op: daemon.unary(op, request, context),
                request_deserializer=control.MESSAGES[request_name].FromString,
                response_serializer=serialize)

        class Handler(grpc.GenericRpcHandler):
            def service(self, details):
                return handlers.get(details.method)

        return Handler()

    def run(self):
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=GRPC_WORKERS),
                             options=SERVER_OPTIONS)
        server.add_generic_rpc_handlers((self.handler(),))
        address = "%s:%d" % (self.bind, self.args.control_port)
        try:
            self.control_port = server.add_insecure_port(address)
            if not self.control_port:  # what an older gRPC returns
                raise RuntimeError("cannot listen on " + address)
        except RuntimeError as error:
            # gRPC does not say why. A socket does.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                cli.bind(sock, (self.bind, self.args.control_port))
            raise OSError(str(error)) from None
        discovery = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        discovery.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        discovery.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        cli.bind(discovery, (self.bind, self.args.discovery_port))
        self.discovery_port = discovery.getsockname()[1]
        server.start()

        threading.Thread(target=self.discovery_loop, args=(discovery,), daemon=True).start()
        threading.Thread(target=self.status_loop, daemon=True).start()

        print("fake_daemon listening on %s:%d discovery=%d serial=%s rate=%.0f"
              % (self.bind, self.control_port, self.discovery_port, self.args.serial, self.rates["rx"]),
              flush=True)

        try:
            while not self.stopping.is_set():
                self.stopping.wait(1.0)
        except KeyboardInterrupt:
            pass
        finally:
            self.stopping.set()
            server.stop(grace=None)


def request_number(text):
    """REQUEST[:N] as (request, number), the first one if N is left out."""
    name, _, number = text.partition(":")
    try:
        return name, int(number or 1)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not of the form REQUEST[:N]" % text) from None


def request_delay(text):
    """REQUEST:MS as (request, seconds)."""
    name, _, ms = text.partition(":")
    try:
        return name, float(ms) / 1000.0
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not of the form REQUEST:MS" % text) from None


def vita_probe():
    return b"plutosky-stream?"


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bind", default="127.0.0.1",
                        help="address to serve on (default %(default)s)")
    parser.add_argument("--control-port", type=cli.port, default=DEFAULT_CONTROL_PORT,
                        help="TCP port of the control service, 0 for any free one "
                             "(default %(default)s)")
    parser.add_argument("--discovery-port", type=cli.port, default=DEFAULT_DISCOVERY_PORT,
                        help="UDP port for discovery, 0 for any free one (default %(default)s)")
    parser.add_argument("--serial", default="FAKE0001",
                        help="serial to report (default %(default)s)")
    parser.add_argument("--name", default="plutosky-stream",
                        help="name to report (default %(default)s)")
    parser.add_argument("--mac", default="02:00:00:00:00:01",
                        help="MAC address to report (default %(default)s)")
    parser.add_argument("--channels", type=int, default=DEFAULT_CHANNELS,
                        help="channels in each direction (default %(default)s)")
    parser.add_argument("--rate", type=cli.rate, default=DEFAULT_RATE_HZ,
                        help="sample rate at the start in Hz (default %(default)s)")
    parser.add_argument("--settle-low", type=int, default=0, metavar="HZ",
                        help="report rates that are not a whole kHz this much below the request")
    parser.add_argument("--window", type=int, default=DEFAULT_WINDOW_PACKETS,
                        help="packets the host may keep outstanding on transmit "
                             "(default %(default)s)")
    parser.add_argument("--max-pps", type=float, default=DEFAULT_MAX_PPS,
                        help="cap on generated packets per second, 0 to send at the sample rate "
                             "(default %(default)s)")
    parser.add_argument("--rx-packets", type=int, default=0,
                        help="stop a receive stream after this many packets, 0 for no limit")
    parser.add_argument("--rx-hole", default="", metavar="N:PACKETS",
                        help="lose the samples of that many packets after the first N")
    parser.add_argument("--rx-leftover", type=int, default=0, metavar="PACKETS",
                        help="hold the last packets of a receive run back until the next one "
                             "starts, as the socket buffer of a busy host does")
    parser.add_argument("--samples-per-packet", type=int, default=0, metavar="N",
                        help="tell the host this packet size, whatever is right")
    parser.add_argument("--tx-latency", type=float, default=0, metavar="MS",
                        help="how long a transmit packet takes to the radio, for which it is late "
                             "if it arrives with less time left")
    parser.add_argument("--fail-after", type=float, default=0, metavar="MS",
                        help="let the first run of every stream stop on its own after this long")
    parser.add_argument("--report-delay", type=float, default=0, metavar="MS",
                        help="hold the report of such a stop back for this long")
    parser.add_argument("--tone-hz", type=float, default=DEFAULT_TONE_HZ,
                        help="frequency of the tone in Hz (default %(default)s)")
    parser.add_argument("--amplitude", type=float, default=DEFAULT_TONE_AMPLITUDE,
                        help="level of the tone, 1 is full scale (default %(default)s)")
    parser.add_argument("--source", default=None,
                        help="npy or 16-bit stereo wav file to stream instead of a tone")
    parser.add_argument("--delay", action="append", default=[], metavar="REQUEST:MS",
                        type=request_delay,
                        help="carry out every request of this kind that much later. Can be given "
                             "more than once")
    parser.add_argument("--stop-timeout-once", action="store_true",
                        help="time out the first stop of a stream, which must then be stopped again")
    parser.add_argument("--refuse", action="append", default=[], metavar="REQUEST[:N]",
                        type=request_number,
                        help="fail the Nth request of this kind, such as start_stream:2, without "
                             "carrying it out. Can be given more than once")
    parser.add_argument("--lose-reply", action="append", default=[], metavar="REQUEST[:N]",
                        type=request_number,
                        help="the same, but carry the request out")
    parser.add_argument("--error-at-clock-change", action="store_true",
                        help="report an error on every stream in the last status report from before "
                             "the first change of the clock")
    parser.add_argument("--verbose", action="store_true", help="print each request")
    return parser.parse_args(argv)


def main(argv=None):
    FakeDaemon(parse_args(argv)).run()
    return 0


if __name__ == "__main__":
    cli.run(main, SourceError)
