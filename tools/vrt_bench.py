#!/usr/bin/env python3
"""Measure a plutosky-stream receive flow.

Reports packets per second, samples per second, sequence gaps, timestamp
continuity and host CPU. It can drive the daemon itself or watch a flow
somebody else set up.

    python3 tools/vrt_bench.py --addr 192.168.200.10 --rate 5000000 --secs 10
    python3 tools/vrt_bench.py --listen 0.0.0.0:31000 --secs 5

Timestamp continuity counts packets whose timestamp is not exactly where the
previous packet ended, which is the same test the SoapySDR module applies. A sample
spans more than one timestamp tick at low rates and where receive and transmit
run at different rates. The daemon says how many; for a flow that something else
set up, --ticks-per-sample does.

The packet count has only 16 values. How many packets are lost comes from the
timestamps where these leave out a whole number of packets that fits the count,
and otherwise from the count alone, which is too low from 16 in a row on.
"""

import argparse
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli
import udp_socket
import vita

with cli.needs("the Python packages grpcio and protobuf"):
    import control

MAX_DATAGRAM_BYTES = 9216
SOCKET_BUFFER_BYTES = 16 << 20
SOCKET_TIMEOUT_S = 0.25
PROGRESS_PERIOD_S = 1.0
CLOCK_TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
BITS_PER_BYTE = 8
FRAME_OVERHEAD_BYTES = 14 + 20 + 8 + 24  # ethernet, IPv4, UDP, then preamble, FCS and gap


def process_cpu_seconds():
    with open("/proc/self/stat", "rb") as handle:
        fields = handle.read().split()
    # utime and stime, after the comm field which may itself contain spaces.
    return (int(fields[13]) + int(fields[14])) / CLOCK_TICKS_PER_SECOND


def system_cpu_times():
    with open("/proc/stat", "rb") as handle:
        fields = handle.readline().split()
    values = [int(v) for v in fields[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def local_address(addr, port):
    """The address of this host that the board sees. The daemon takes packets for a
    stream only from the address the stream was opened with."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((addr, port))
        return probe.getsockname()[0]


class Bench:
    def __init__(self, args):
        self.args = args
        self.packets = 0
        self.samples = 0
        self.payload_bytes = 0
        self.wire_bytes = 0
        self.sequence_gaps = 0
        self.lost_packets = 0
        self.time_jumps = 0
        self.missing_samples = 0
        self.largest_jump = 0
        self.malformed = 0
        self.socket_drops = None
        self.bursts = 0
        self.last_count = None
        self.last_elems = 0
        self.last_ended_burst = False
        self.last_end_tick = None
        self.first_tick = None
        self.last_tick = None

    def lost_before(self, packet):
        missing = vita.count_gap(self.last_count, packet["count"])
        jump = packet["ticks"] - self.last_end_tick
        ticks_per_packet = self.last_elems * self.args.ticks_per_sample
        # The time between two bursts is no loss.
        if jump > 0 and ticks_per_packet and not self.last_ended_burst:
            lost, rest = divmod(jump, ticks_per_packet)
            if rest == 0 and lost % vita.PACKET_COUNT_MODULUS == missing:
                return lost
        return missing

    def consume(self, datagram):
        try:
            packet = vita.parse_packet(datagram)
        except vita.VitaError:
            self.malformed += 1
            return
        if self.args.stream_id is not None and packet["stream_id"] != self.args.stream_id:
            return
        if packet["packet_type"] != vita.PACKET_TYPE_DATA:
            return
        if not packet["payload"]:
            return

        fmt = packet["format"]
        if fmt is None:
            self.malformed += 1
            return
        samples = vita.samples_in_payload(fmt, len(packet["payload"]))
        if self.args.samples_per_packet:
            samples = min(samples, self.args.samples_per_packet)

        if self.last_count is not None:
            lost = self.lost_before(packet)
            if lost:
                self.sequence_gaps += 1
                self.lost_packets += lost
        self.last_count = packet["count"]

        if self.last_end_tick is not None:
            jump = packet["ticks"] - self.last_end_tick
            if jump:
                # From here on in samples.
                jump = int(jump / self.args.ticks_per_sample)
                self.time_jumps += 1
                self.missing_samples += max(jump, 0)
                self.largest_jump = max(self.largest_jump, abs(jump))
        if self.first_tick is None:
            self.first_tick = packet["ticks"]

        self.last_elems = samples // max(1, self.args.channels)
        self.last_ended_burst = packet["end_of_burst"]
        self.last_end_tick = packet["ticks"] + self.last_elems * self.args.ticks_per_sample
        self.last_tick = packet["ticks"]
        self.packets += 1
        self.samples += samples
        self.payload_bytes += len(packet["payload"])
        self.wire_bytes += len(datagram) + FRAME_OVERHEAD_BYTES
        if packet["end_of_burst"]:
            self.bursts += 1

    def report(self, elapsed, cpu_seconds, system_busy, rate):
        pps = self.packets / elapsed if elapsed else 0.0
        sps = self.samples / elapsed if elapsed else 0.0
        mbit = self.wire_bytes * BITS_PER_BYTE / elapsed / 1e6 if elapsed else 0.0
        cpu = cpu_seconds / elapsed * 100.0 if elapsed else 0.0

        print("packets      %d (%.0f/s)" % (self.packets, pps))
        print("samples      %d (%.3f MS/s)" % (self.samples, sps / 1e6))
        print("payload      %.1f MB (%.1f Mbit/s on the wire)"
              % (self.payload_bytes / 1e6, mbit))
        print("sequence     %d gaps, %d packets lost" % (self.sequence_gaps, self.lost_packets))
        print("timestamps   %d discontinuities, %d end of burst"
              % (self.time_jumps, self.bursts))
        print("sample gaps  %d missing, largest jump %d samples"
              % (self.missing_samples, self.largest_jump))
        print("malformed    %d" % self.malformed)
        print("cpu          %.1f%% of one core in this process, %.1f%% busy across the host"
              % (cpu, system_busy))
        if rate:
            print("rate         %.0f Hz configured, %.1f%% of it received"
                  % (rate, sps / (rate * max(1, self.args.channels)) * 100.0))
        print("RESULT packets=%d samples=%d pps=%.0f sps=%.0f mbit=%.1f gaps=%d lost=%d "
              "time_jumps=%d missing_samples=%d largest_jump=%d malformed=%d cpu=%.1f secs=%.3f "
              "socket_drops=%s"
              % (self.packets, self.samples, pps, sps, mbit, self.sequence_gaps,
                 self.lost_packets, self.time_jumps, self.missing_samples,
                 self.largest_jump, self.malformed, cpu, elapsed,
                 "n/a" if self.socket_drops is None else self.socket_drops))


def run(args):
    bench = Bench(args)
    client = None
    stream = None
    rate = 0.0

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    udp_socket.enlarge_receive_buffer(sock, SOCKET_BUFFER_BYTES)
    sock.settimeout(SOCKET_TIMEOUT_S)

    if args.listen:
        cli.bind(sock, args.listen)
    else:
        sock.bind(("0.0.0.0", 0))
        client = control.ControlClient(args.addr, args.port, client="vrt_bench")
        if args.rate:
            client.request("set_sample_rate", hz=int(args.rate))
        rates = client.request("get_sample_rate", dir="rx")
        rate = float(rates["hz"])
        args.ticks_per_sample = rates["rx_ticks_per_sample"]
        chans = list(range(max(1, args.channels)))
        stream = client.request("open_stream", dir="rx", chans=chans, format=args.wire,
                                mtu=args.mtu, host_ip=local_address(args.addr, args.port),
                                host_port=sock.getsockname()[1])
        args.stream_id = stream["stream_id"]
        args.samples_per_packet = stream["samples_per_packet"]
        print("stream 0x%08x %s mtu=%d samples_per_packet=%d window=%d rate=%.0f"
              % (stream["stream_id"], args.wire, args.mtu, stream["samples_per_packet"],
                 stream["window"], rate))
        # The daemon needs a datagram from the host before it can build the header
        # template, exactly as the SoapySDR module does after open_stream.
        hello = vita.build_packet(stream["stream_id"],
                                  vita.PACKET_CLASS_BY_FORMAT[args.wire], 0, 0, b"")
        sock.sendto(hello, (args.addr, stream["data_port"]))
        client.request("start_stream", stream_id=stream["stream_id"])

    start = time.monotonic()
    cpu_start = process_cpu_seconds()
    system_start = system_cpu_times()
    deadline = start + args.secs
    next_progress = start + PROGRESS_PERIOD_S
    last_packets = 0

    try:
        while time.monotonic() < deadline:
            try:
                datagram, _peer = sock.recvfrom(MAX_DATAGRAM_BYTES)
            except socket.timeout:
                continue
            bench.consume(datagram)
            now = time.monotonic()
            if args.progress and now >= next_progress:
                print("  %.0fs %d packets (%d/s)"
                      % (now - start, bench.packets, bench.packets - last_packets))
                last_packets = bench.packets
                next_progress = now + PROGRESS_PERIOD_S
    except KeyboardInterrupt:
        pass

    elapsed = time.monotonic() - start
    cpu_seconds = process_cpu_seconds() - cpu_start
    system_end = system_cpu_times()
    busy_total = system_end[0] - system_start[0]
    busy_idle = system_end[1] - system_start[1]
    system_busy = (busy_total - busy_idle) / busy_total * 100.0 if busy_total else 0.0

    last_status = None
    board_errors = []
    failed = False
    if client is not None and stream is not None:
        for op in ("stop_stream", "close_stream"):
            try:
                client.request(op, stream_id=stream["stream_id"])
            except control.ControlError as error:
                print(error, file=sys.stderr)
                failed = True
        statuses = [event for event in client.drain_events()
                    if event.get("event") == "status"
                    and event.get("stream_id") == stream["stream_id"]]
        if statuses:
            last_status = statuses[-1]
        # The board tells once why a stream stopped on its own.
        board_errors = [status["error"] for status in statuses if status["error"]]
        client.close()
    bench.socket_drops = udp_socket.receive_drops(sock)
    sock.close()

    bench.report(elapsed, cpu_seconds, system_busy, rate)
    if last_status is not None:
        print("BOARD_STATUS produced=%d consumed=%d overflow=%d gaps=%d late=%d underrun=%d"
              % tuple(last_status[key] for key in
                      ("produced", "consumed", "overflow", "gaps", "late", "underrun")))
    for error in board_errors:
        print("BOARD_ERROR %s" % error)
    return 0 if bench.packets and not failed and not board_errors else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--addr", default="127.0.0.1",
                        help="address of the board or stand-in (default %(default)s)")
    parser.add_argument("--port", type=cli.port, default=control.DEFAULT_CONTROL_PORT,
                        help="its control port (default %(default)s)")
    parser.add_argument("--listen", default=None, type=cli.endpoint, metavar="ADDRESS:PORT",
                        help="watch an existing flow that arrives here instead")
    parser.add_argument("--wire", default="cs12", choices=list(vita.FORMATS),
                        help="wire format (default %(default)s)")
    parser.add_argument("--mtu", type=int, default=1500, choices=(1500, 9000),
                        help="MTU of the stream (default %(default)s, the only one of a board)")
    parser.add_argument("--channels", type=int, default=1,
                        help="channels to receive (default %(default)s)")
    parser.add_argument("--rate", type=cli.rate, default=0.0,
                        help="sample rate to set in Hz (default: leave it as it is)")
    parser.add_argument("--secs", type=cli.seconds, default=5.0,
                        help="how long to receive (default %(default)s)")
    parser.add_argument("--stream-id", type=cli.number, default=None,
                        help="with --listen, count only this stream, decimal or 0x hex")
    parser.add_argument("--samples-per-packet", type=int, default=0,
                        help="with --listen, count at most this many samples in a packet")
    parser.add_argument("--ticks-per-sample", type=int, default=1,
                        help="timestamp ticks a receive sample spans, for --listen")
    parser.add_argument("--progress", action="store_true", help="print a line every second")
    return run(parser.parse_args(argv))


if __name__ == "__main__":
    cli.run(main, control.ControlError)
