"""The packet tools against the fake daemon and against a synthetic capture."""

import argparse
import os
import re
import shutil
import socket
import struct
import subprocess
import sys

import pytest
from google.protobuf import descriptor_pb2

import control
import udp_socket
import vita
import vrt_bench
import vrt_dump

BENCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vrt_bench.py")
DUMP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vrt_dump.py")

PCAP_MAGIC = 0xA1B2C3D4
PCAP_VERSION_MAJOR = 2
PCAP_VERSION_MINOR = 4
PCAP_SNAPLEN = 65535
LINKTYPE_ETHERNET = 1
IP_PROTOCOL_UDP = 17
IPV4_VERSION_IHL = 0x45
IPV4_TTL = 64
BENCH_SECONDS = 1.0
BENCH_RATE_HZ = 1000000
BENCH_ATTEMPTS = 3
RESULT_LINE = re.compile(r"^RESULT (?P<fields>.*)$", re.MULTILINE)
CAPTURE_PACKETS = 6


def say_hello(daemon, stream, source=""):
    """Sends the datagram that a stream waits for before it starts."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((source, 0))
        sock.sendto(vita.build_packet(stream["stream_id"], vita.PACKET_CLASS_BY_FORMAT["cs12"],
                                      0, 0, b""), (daemon.addr, stream["data_port"]))


def ethernet_frame(payload, sport=31000, dport=31001):
    udp = struct.pack(">HHHH", sport, dport, 8 + len(payload), 0) + payload
    ip = struct.pack(">BBHHHBBH4s4s", IPV4_VERSION_IHL, 0, 20 + len(udp), 0, 0, IPV4_TTL,
                     IP_PROTOCOL_UDP, 0, bytes([192, 168, 2, 1]),
                     bytes([192, 168, 2, 10])) + udp
    return b"\x02\x00\x00\x00\x00\x01\x02\x00\x00\x00\x00\x02\x08\x00" + ip


@pytest.fixture(scope="module")
def capture(tmp_path_factory):
    """A pcap holding one packet of each wire format, the last ending a burst."""
    path = tmp_path_factory.mktemp("capture") / "stream.pcap"
    blob = struct.pack("<IHHiIII", PCAP_MAGIC, PCAP_VERSION_MAJOR, PCAP_VERSION_MINOR, 0, 0,
                       PCAP_SNAPLEN, LINKTYPE_ETHERNET)
    tick = 0
    for n in range(CAPTURE_PACKETS):
        fmt = vita.FORMATS[n % len(vita.FORMATS)]
        count = vita.BFP8_BLOCK_SAMPLES if fmt == "bfp8" else 8
        samples = [(100 + n + k, -(100 + n + k)) for k in range(count)]
        packet = vita.build_packet(0xA001, vita.PACKET_CLASS_BY_FORMAT[fmt], n, tick,
                                   vita.pack(fmt, samples),
                                   end_of_burst=(n == CAPTURE_PACKETS - 1))
        tick += count
        frame = ethernet_frame(packet)
        blob += struct.pack("<IIII", 1700000000 + n, n * 1000, len(frame), len(frame)) + frame
    path.write_bytes(blob)
    return str(path)


def test_vrt_dump_reads_a_capture(capture):
    completed = subprocess.run([sys.executable, DUMP, "--pcap", capture, "--samples", "2"],
                               capture_output=True, text=True, check=True)
    text = completed.stdout
    assert "SUMMARY packets=%d" % CAPTURE_PACKETS in text
    assert "sequence_gaps=0" in text
    assert "malformed=0" in text
    assert "bursts=1" in text
    for fmt in vita.FORMATS:
        assert fmt in text, "no %s packet in the dump\n%s" % (fmt, text)
    assert "END_BURST" in text


def test_vrt_dump_writes_samples(capture, tmp_path):
    npy = tmp_path / "samples.npy"
    wav = tmp_path / "samples.wav"
    subprocess.run([sys.executable, DUMP, "--pcap", capture, "--quiet",
                    "--npy", str(npy), "--wav", str(wav)], capture_output=True, text=True,
                   check=True)

    import numpy
    import wave

    data = numpy.load(str(npy))
    assert data.dtype == numpy.complex64
    assert len(data) == 4 * 8 + 2 * vita.BFP8_BLOCK_SAMPLES
    with wave.open(str(wav)) as handle:
        assert handle.getnchannels() == 2
        assert handle.getsampwidth() == 2
        assert handle.getnframes() == len(data)


def test_vrt_dump_filters_by_stream_id(capture):
    completed = subprocess.run(
        [sys.executable, DUMP, "--pcap", capture, "--quiet", "--stream-id", "0xbeef"],
        capture_output=True, text=True)
    assert "SUMMARY packets=0" in completed.stdout


def write_pcap(path, datagrams):
    blob = struct.pack("<IHHiIII", PCAP_MAGIC, PCAP_VERSION_MAJOR, PCAP_VERSION_MINOR, 0, 0,
                       PCAP_SNAPLEN, LINKTYPE_ETHERNET)
    for n, datagram in enumerate(datagrams):
        frame = ethernet_frame(datagram)
        blob += struct.pack("<IIII", 1700000000, n, len(frame), len(frame)) + frame
    path.write_bytes(blob)


def cs12_packet(count, ticks, samples=8, stream_id=0xA001, end_of_burst=False):
    return vita.build_packet(stream_id, vita.PACKET_CLASS_BY_FORMAT["cs12"], count % 16, ticks,
                             vita.pack("cs12", [(100, -100)] * samples),
                             end_of_burst=end_of_burst)


def test_vrt_dump_can_end_at_once(capsys):
    assert vrt_dump.main(["--listen", "127.0.0.1:0", "--timeout", "0"]) == 1
    assert capsys.readouterr().out.startswith("SUMMARY packets=0 ")


def dump_summary(capsys, *options):
    assert vrt_dump.main([*options, "--quiet"]) == 0
    summary = capsys.readouterr().out.splitlines()[-1]
    assert summary.startswith("SUMMARY ")
    return dict(token.split("=") for token in summary.split()[1:])


# The size word is right for none of these: 0, 1 and 5 words with a trailer or
# without, where the header alone takes 6.
@pytest.mark.parametrize("word", [0x1C100000, 0x4C000000, 0x1C100001, 0x1C100005, 0x18100003])
def test_vrt_dump_goes_on_after_a_datagram_that_is_no_packet(tmp_path, capsys, word):
    bad = struct.pack(">I", word) + cs12_packet(1, 8)[4:]
    write_pcap(tmp_path / "bad.pcap", [cs12_packet(0, 0), bad, cs12_packet(1, 8)])
    fields = dump_summary(capsys, "--pcap", str(tmp_path / "bad.pcap"))
    assert fields["packets"] == "2"
    assert fields["malformed"] == "1"
    assert fields["sequence_gaps"] == "0"


def test_vrt_dump_does_not_take_the_hello_for_a_packet_of_the_stream(tmp_path, capsys):
    hello = vita.build_packet(0xA001, vita.PACKET_CLASS_BY_FORMAT["cs12"], 0, 0, b"")
    run = [cs12_packet(n, 8 * n) for n in range(40)]
    write_pcap(tmp_path / "hello.pcap", [hello, *run, hello, *run])
    assert dump_summary(capsys, "--pcap",
                        str(tmp_path / "hello.pcap"))["sequence_gaps"] == "0"


@pytest.mark.parametrize("start", [40 * 8 + 1003, 0], ids=["later", "clock_set_back"])
@pytest.mark.parametrize("before", range(33, 49))
def test_vrt_dump_does_not_count_a_new_start_as_a_loss(tmp_path, capsys, before, start):
    write_pcap(tmp_path / "restart.pcap",
               [cs12_packet(n, 8 * n) for n in range(before)]
               + [cs12_packet(n, start + 8 * n) for n in range(40)])
    assert dump_summary(capsys, "--pcap",
                        str(tmp_path / "restart.pcap"))["sequence_gaps"] == "0"


@pytest.mark.parametrize("lost", [1, 7, 15])
@pytest.mark.parametrize("first_lost", range(16, 33))
def test_vrt_dump_counts_a_loss_wherever_the_count_stands(tmp_path, capsys, first_lost, lost):
    write_pcap(tmp_path / "loss.pcap",
               [cs12_packet(n, 8 * n) for n in range(80)
                if not first_lost <= n < first_lost + lost])
    assert dump_summary(capsys, "--pcap",
                        str(tmp_path / "loss.pcap"))["sequence_gaps"] == str(lost)


@pytest.mark.parametrize("lost", [1, 3])
def test_vrt_dump_counts_a_loss_among_packets_of_different_sizes(tmp_path, capsys, lost):
    """The module cuts each write into full packets and a rest."""
    packets, ticks = [], 0
    for n in range(60):
        samples = 5 if n % 3 == 2 else 8
        packets.append(cs12_packet(n, ticks, samples))
        ticks += samples
    # The packet behind the loss is the one with count 0.
    first_lost = 48 - lost
    write_pcap(tmp_path / "sizes.pcap", packets[:first_lost] + packets[48:])
    assert dump_summary(capsys, "--pcap",
                        str(tmp_path / "sizes.pcap"))["sequence_gaps"] == str(lost)


def test_vrt_dump_counts_a_loss_between_two_bursts(tmp_path, capsys):
    """The host's count goes on from one burst to the next, at whatever time that starts."""
    first = [cs12_packet(n, 8 * n, end_of_burst=n == 13) for n in range(14)]
    second = [cs12_packet(n, 1003 + 8 * (n - 14)) for n in range(14, 30)]
    write_pcap(tmp_path / "bursts.pcap", first + second[2:])
    assert dump_summary(capsys, "--pcap", str(tmp_path / "bursts.pcap"))["sequence_gaps"] == "2"


def pcapng_block(kind, body):
    length = struct.pack("<I", 12 + len(body))
    return struct.pack("<I", kind) + length + body + length


def pcapng_section():
    return pcapng_block(vrt_dump.PCAPNG_BLOCK_SECTION_HEADER,
                        struct.pack("<IHHq", vrt_dump.PCAPNG_BYTE_ORDER_MAGIC, 1, 0, -1))


def pcapng_packet(interface, time, frame):
    return pcapng_block(vrt_dump.PCAPNG_BLOCK_ENHANCED_PACKET,
                        struct.pack("<IIIII", interface, time >> 32, time & 0xFFFFFFFF,
                                    len(frame), len(frame)) + frame + bytes(-len(frame) % 4))


@pytest.mark.parametrize("end, code", [(bytes(16), 2),  # as a power cut can leave it
                                       (b"\x06\0\0\0\xff\0\0\0cut", 0)])
def test_vrt_dump_shows_what_came_before_the_damage(tmp_path, end, code):
    capture, samples = tmp_path / "capture.pcapng", tmp_path / "samples.npy"
    capture.write_bytes(
        pcapng_section()
        + pcapng_block(vrt_dump.PCAPNG_BLOCK_INTERFACE_DESCRIPTION,
                       struct.pack("<HHI", LINKTYPE_ETHERNET, 0, 0))
        + pcapng_packet(0, 0, ethernet_frame(cs12_packet(0, 0))) + end)
    done = subprocess.run([sys.executable, DUMP, "--pcap", str(capture), "--npy", str(samples)],
                          capture_output=True, text=True)
    assert done.returncode == code
    assert "SUMMARY packets=1 samples=8" in done.stdout
    assert samples.exists()
    assert ("the capture is damaged" in done.stderr) == (code == 2)


@pytest.mark.parametrize("endian", "<>")
@pytest.mark.parametrize("magic, units", [(0xA1B2C3D4, 10 ** 6), (0xA1B23C4D, 10 ** 9)])
def test_vrt_dump_reads_captures_of_every_kind_of_computer(tmp_path, endian, magic, units):
    frame = ethernet_frame(cs12_packet(0, 0))
    (tmp_path / "capture.pcap").write_bytes(
        struct.pack(endian + "IHHiIII", magic, PCAP_VERSION_MAJOR, PCAP_VERSION_MINOR, 0, 0,
                    PCAP_SNAPLEN, LINKTYPE_ETHERNET)
        + struct.pack(endian + "IIII", 1700000000, units // 4, len(frame), len(frame)) + frame)
    (time, payload), = vrt_dump.read_pcap(str(tmp_path / "capture.pcap"))
    assert time == pytest.approx(1700000000.25, abs=1e-3)
    assert payload == cs12_packet(0, 0)


@pytest.mark.parametrize("resolution, units", [(None, 10 ** 6), (6, 10 ** 6), (9, 10 ** 9),
                                               (0x80 | 20, 2 ** 20)])
def test_vrt_dump_reads_the_times_in_the_units_of_the_interface(tmp_path, resolution, units):
    # The name comes first, and is padded to four bytes.
    options = struct.pack("<HH4s", 2, 2, b"lo")
    if resolution is not None:
        options += struct.pack("<HHB3x", vrt_dump.PCAPNG_OPTION_IF_TSRESOL, 1, resolution)
    options += struct.pack("<HH", 0, 0)
    frame = ethernet_frame(cs12_packet(0, 0))
    blob = pcapng_section()
    # Each interface has its own resolution.
    blob += pcapng_block(vrt_dump.PCAPNG_BLOCK_INTERFACE_DESCRIPTION,
                         struct.pack("<HHI", LINKTYPE_ETHERNET, 0, 0))
    blob += pcapng_block(vrt_dump.PCAPNG_BLOCK_INTERFACE_DESCRIPTION,
                         struct.pack("<HHI", LINKTYPE_ETHERNET, 0, 0) + options)
    for interface, per_second in ((0, 10 ** 6), (1, units)):
        time = int(1700000000.25 * per_second)
        blob += pcapng_packet(interface, time, frame)
    (tmp_path / "times.pcapng").write_bytes(blob)
    times = [time for time, _ in vrt_dump.read_pcap(str(tmp_path / "times.pcapng"))]
    assert times == pytest.approx([1700000000.25, 1700000000.25], abs=1e-3)


@pytest.fixture
def dump_listening(monkeypatch):
    """Runs the dump tool on a port of its own and has send(address) send to it once
    the socket is there. The socket's buffer is only as large as given."""
    def run(send, options, buffer_bytes=None):
        listen, enlarge = vrt_dump.listen_socket, udp_socket.enlarge_receive_buffer
        granted = []

        def limited(sock, size):
            if buffer_bytes:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer_bytes)
            else:
                enlarge(sock, size)
            granted.append(sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF))
            return granted[-1]

        def listen_then_send(endpoint, timeout):
            sock = listen(endpoint, timeout)
            send(sock.getsockname())
            return sock

        monkeypatch.setattr(udp_socket, "enlarge_receive_buffer", limited)
        monkeypatch.setattr(vrt_dump, "listen_socket", listen_then_send)
        code = vrt_dump.main(["--listen", "127.0.0.1:0", "--timeout", "0.3", *options])
        return code, granted
    return run


def send_all(datagrams):
    def send(address):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for datagram in datagrams:
                sock.sendto(datagram, address)
    return send


@pytest.mark.skipif(not os.path.exists(udp_socket.PROC_NET_UDP), reason="needs /proc/net/udp")
def test_vrt_dump_tells_what_its_own_socket_dropped(dump_listening, capsys):
    sent = 2000
    code, granted = dump_listening(
        send_all([cs12_packet(n, 400 * n, 400) for n in range(sent)]), ["--quiet"],
        buffer_bytes=1 << 16)
    fields = dict(token.split("=") for token in capsys.readouterr().out.split()[1:])
    assert code == 0
    assert granted, "the tool did not ask for a larger receive buffer"
    assert int(fields["socket_drops"]) > 0
    assert int(fields["packets"]) + int(fields["socket_drops"]) == sent


def test_a_large_receive_buffer_is_left_as_it_is():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 17)
        present = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        assert udp_socket.enlarge_receive_buffer(sock, 1 << 14) == present
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF) == present
        assert udp_socket.enlarge_receive_buffer(sock, 1 << 18) > present


def test_vrt_dump_ends_with_its_summary_at_ctrl_c(tmp_path, dump_listening, monkeypatch, capsys):
    read = vrt_dump.read_socket

    def interrupted(sock):
        packets = read(sock)
        yield next(packets)
        raise KeyboardInterrupt

    monkeypatch.setattr(vrt_dump, "read_socket", interrupted)
    npy = tmp_path / "out.npy"
    code, _ = dump_listening(send_all([cs12_packet(0, 0)]), ["--quiet", "--npy", str(npy)])
    assert code == 0
    assert "SUMMARY packets=1 " in capsys.readouterr().out
    assert npy.exists()


def test_vrt_dump_counts_only_the_packets_of_the_stream_it_shows(dump_listening, capsys):
    datagrams = [cs12_packet(n // 2, 8 * (n // 2), stream_id=0xA001 + n % 2) for n in range(40)]
    code, _ = dump_listening(send_all(datagrams),
                             ["--quiet", "--stream-id", "0xA002", "--count", "15"])
    assert code == 0
    assert "SUMMARY packets=15 " in capsys.readouterr().out


def result_fields(text):
    result = RESULT_LINE.search(text)
    assert result is not None, text
    return dict(token.split("=") for token in result.group("fields").split())


def run_vrt_bench(daemon, *options):
    # A run in which the bench's own socket dropped datagrams, which the kernel
    # counts, says nothing about the stream and is repeated.
    for _ in range(BENCH_ATTEMPTS):
        completed = subprocess.run(
            [sys.executable, BENCH, "--addr", daemon.addr, "--port", str(daemon.port),
             "--secs", str(BENCH_SECONDS), *options],
            capture_output=True, text=True, check=True)
        fields = result_fields(completed.stdout)
        if fields["socket_drops"] in ("0", "n/a"):
            break
    else:
        pytest.fail("the bench's socket dropped datagrams in each of %d runs" % BENCH_ATTEMPTS)

    assert int(fields["packets"]) > 0
    assert int(fields["samples"]) > 0
    assert int(fields["gaps"]) == 0
    assert int(fields["lost"]) == 0
    assert int(fields["time_jumps"]) == 0
    assert int(fields["malformed"]) == 0
    assert float(fields["pps"]) > 0
    assert "cpu" in fields


@pytest.mark.parametrize("wire,mtu", [("cs12", 1500), ("cs8", 1500), ("bfp8", 9000)])
def test_vrt_bench_measures_a_stream(daemon, wire, mtu):
    # The fake daemon is shared by the whole session, so the rate is set here
    # rather than left at whatever an earlier test chose.
    run_vrt_bench(daemon, "--wire", wire, "--mtu", str(mtu), "--rate", str(BENCH_RATE_HZ))


def test_vrt_bench_follows_timestamps_that_run_faster_than_the_samples(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        client.request("set_sample_rate", dir="tx", hz=8 * BENCH_RATE_HZ)
        rates = client.request("set_sample_rate", dir="rx", hz=BENCH_RATE_HZ)
        assert rates["rx_ticks_per_sample"] == 8
        run_vrt_bench(daemon)
        client.request("set_sample_rate", hz=BENCH_RATE_HZ)


def consumed(packets, **options):
    """The bench after these packets."""
    args = argparse.Namespace(**{"stream_id": None, "samples_per_packet": 0, "channels": 1,
                                 "ticks_per_sample": 1, **options})
    bench = vrt_bench.Bench(args)
    for packet in packets:
        bench.consume(packet)
    return bench


@pytest.mark.parametrize("ticks_per_sample", [1, 8])
@pytest.mark.parametrize("lost", [1, 15, 16, 17, 100, 160])
def test_vrt_bench_counts_every_packet_of_a_large_loss(lost, ticks_per_sample):
    packets = [cs12_packet(n, 1000 + 8 * n * ticks_per_sample) for n in range(300)]
    bench = consumed(packets[:100] + packets[100 + lost:], ticks_per_sample=ticks_per_sample)
    assert (bench.sequence_gaps, bench.lost_packets) == (1, lost)
    assert bench.missing_samples == 8 * lost


def test_vrt_bench_takes_samples_that_the_board_dropped_for_no_lost_packets():
    """The count goes on over them, so it tells them from packets."""
    bench = consumed([cs12_packet(n, 8 * n + (8 * 20 if n >= 100 else 0)) for n in range(200)])
    assert (bench.sequence_gaps, bench.lost_packets) == (0, 0)
    assert bench.missing_samples == 8 * 20


def test_vrt_bench_takes_the_time_between_bursts_for_no_loss():
    bench = consumed([cs12_packet(n, 8 * n + (8 * 16 if n >= 100 else 0), end_of_burst=n == 99)
                      for n in range(200)])
    assert (bench.sequence_gaps, bench.lost_packets) == (0, 0)


def test_vrt_bench_counts_packets_lost_on_the_way_from_the_daemon(daemon, monkeypatch, capsys):
    lost = 100

    class LossySocket(socket.socket):
        received = 0

        def recvfrom(self, size):
            LossySocket.received += 1
            if LossySocket.received == 50:
                for _ in range(lost):
                    super().recvfrom(size)
            return super().recvfrom(size)

    monkeypatch.setattr(vrt_bench.socket, "socket", LossySocket)
    for _ in range(BENCH_ATTEMPTS):
        LossySocket.received = 0
        assert vrt_bench.main(["--addr", daemon.addr, "--port", str(daemon.port),
                               "--secs", str(BENCH_SECONDS)]) == 0
        fields = result_fields(capsys.readouterr().out)
        if fields["socket_drops"] in ("0", "n/a"):
            break
    assert (fields["gaps"], fields["lost"]) == ("1", str(lost))


def test_vrt_bench_shows_a_hole_of_sixteen_packets(daemon_with, capsys):
    """The count stands where it would without the hole. Only the time shows it."""
    daemon = daemon_with("--rx-hole", "50:16")
    assert vrt_bench.main(["--addr", daemon.addr, "--port", str(daemon.port),
                           "--secs", str(BENCH_SECONDS)]) == 0
    fields = result_fields(capsys.readouterr().out)
    assert int(fields["lost"]) >= 16
    assert int(fields["missing_samples"]) >= 16 * vita.samples_per_packet("cs12", 1500)


def test_vrt_bench_fails_when_the_stream_stops_on_its_own(daemon_with, capsys):
    daemon = daemon_with("--fail-after", "300")
    assert vrt_bench.main(["--addr", daemon.addr, "--port", str(daemon.port),
                           "--secs", "1.5"]) == 1
    text = capsys.readouterr().out
    assert int(result_fields(text)["packets"]) > 0
    assert "BOARD_ERROR the stream pump stopped" in text


@pytest.mark.parametrize("op", ["stop_stream", "close_stream"])
def test_vrt_bench_fails_when_the_board_refuses_to_end_the_stream(daemon_with, capsys, op):
    daemon = daemon_with("--refuse", op + ":1")
    assert vrt_bench.main(["--addr", daemon.addr, "--port", str(daemon.port),
                           "--secs", "0.3"]) == 1
    captured = capsys.readouterr()
    assert int(result_fields(captured.out)["packets"]) > 0
    assert op + ": " in captured.err and "injected failure" in captured.err
    # A stream that could not be stopped is closed all the same.
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        client.request("set_sample_rate", hz=BENCH_RATE_HZ)


def test_vrt_bench_compares_two_channels_with_the_rate_of_one(capsys):
    bench = consumed([cs12_packet(n, 4 * n) for n in range(100)], channels=2)
    assert bench.time_jumps == 0
    bench.report(1.0, 0.0, 0.0, 400.0)
    assert "400 Hz configured, 100.0% of it received" in capsys.readouterr().out


def test_vrt_bench_counts_what_a_full_link_carries():
    """An Ethernet frame of 1500 bytes takes 1538 on the wire."""
    datagram = cs12_packet(0, 0, 481)
    bench = consumed([datagram])
    assert bench.wire_bytes == len(datagram) + vita.IPV4_HEADER_BYTES + vita.UDP_HEADER_BYTES + 38


def test_vrt_bench_counts_what_is_missing_in_samples(monkeypatch, capsys):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    payload = vita.pack("cs12", [(1, 1)] * 8)
    # Eight ticks a sample; packet 2 is lost.
    packets = [vita.build_packet(1, vita.PACKET_CLASS_BY_FORMAT["cs12"], n, 1000 + n * 64,
                                 payload) for n in (0, 1, 3, 4)]
    receive = iter(packets)

    class Socket(socket.socket):
        def recvfrom(self, size):
            packet = next(receive, None)
            if packet is None:
                raise KeyboardInterrupt
            return packet, None

    monkeypatch.setattr(vrt_bench.socket, "socket", Socket)
    assert vrt_bench.main(["--listen", "127.0.0.1:%d" % port, "--ticks-per-sample", "8"]) == 0
    result = RESULT_LINE.search(capsys.readouterr().out).group("fields")
    assert "gaps=1 lost=1 time_jumps=1 missing_samples=8 largest_jump=8" in result


def test_control_rejects_an_unknown_operation(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        with pytest.raises(control.ControlError):
            client.request("set_warp")


def test_control_rejects_a_bad_enum_value(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        with pytest.raises(control.ControlError):
            client.request("get_gain", dir="sideways", chan=0)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs all of 127.0.0.0/8")
def test_a_stream_starts_only_for_the_host_it_was_opened_for(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        with pytest.raises(control.ControlError):
            client.request("open_stream", dir="rx", chans=[0], format="cs12", mtu=1500,
                           host_ip="localhost", host_port=0)
        stream = client.request("open_stream", dir="rx", chans=[0], format="cs12", mtu=1500,
                                host_ip="127.0.0.1", host_port=0)
        say_hello(daemon, stream, "127.0.0.2")
        with pytest.raises(control.ControlError, match="no hello"):
            client.request("start_stream", stream_id=stream["stream_id"])
        say_hello(daemon, stream, "127.0.0.1")
        client.request("start_stream", stream_id=stream["stream_id"])
        client.request("stop_stream", stream_id=stream["stream_id"])
        client.request("close_stream", stream_id=stream["stream_id"])


def test_sample_rate_is_locked_while_a_stream_runs(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        stream = client.request("open_stream", dir="rx", chans=[0], format="cs12", mtu=1500,
                                host_ip=daemon.addr, host_port=0)
        say_hello(daemon, stream)
        client.request("start_stream", stream_id=stream["stream_id"])
        try:
            with pytest.raises(control.ControlError):
                client.request("set_sample_rate", hz=30720000)
        finally:
            client.request("stop_stream", stream_id=stream["stream_id"])
            client.request("close_stream", stream_id=stream["stream_id"])


def test_the_rate_in_force_can_be_set_again_while_a_stream_runs(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        client.request("set_sample_rate", dir="rx", hz=10000000)
        client.request("set_sample_rate", dir="tx", hz=4000000)
        stream = client.request("open_stream", dir="tx", chans=[0], format="cs12", mtu=1500,
                                host_ip=daemon.addr, host_port=0)
        say_hello(daemon, stream)
        client.request("start_stream", stream_id=stream["stream_id"])
        try:
            with pytest.raises(control.ControlError):
                client.request("set_sample_rate", dir="rx", hz=10000000)
            rates = client.request("set_sample_rate", dir="rx", hz=4000000)
            assert (rates["rx_hz"], rates["tx_hz"]) == (4000000, 4000000)
            # The 4 MS/s that replaced the receive rate is now the one asked for.
            other = client.request("open_stream", dir="rx", chans=[0], format="cs12", mtu=1500,
                                   host_ip=daemon.addr, host_port=0)
            client.request("close_stream", stream_id=other["stream_id"])
        finally:
            client.request("stop_stream", stream_id=stream["stream_id"])
            client.request("close_stream", stream_id=stream["stream_id"])


def test_status_events_arrive_for_an_open_stream(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        stream = client.request("open_stream", dir="rx", chans=[0], format="cs12", mtu=1500,
                                host_ip=daemon.addr, host_port=0)
        say_hello(daemon, stream)
        client.request("start_stream", stream_id=stream["stream_id"])
        events = []
        for _ in range(20):
            events.extend(client.drain_events(timeout=0.2))
            if events:
                break
        client.request("stop_stream", stream_id=stream["stream_id"])
        client.request("close_stream", stream_id=stream["stream_id"])

    assert events, "no status events arrived"
    status = events[0]
    assert status["event"] == "status"
    assert status["stream_id"] == stream["stream_id"]
    for key in ("produced", "consumed", "late", "underrun", "overflow", "gaps", "ticks"):
        assert key in status


def test_the_compiled_descriptor_matches_the_proto(tmp_path):
    protoc = shutil.which("protoc")
    if protoc is None:
        pytest.skip("protoc is not installed")
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    out = tmp_path / "control.desc"
    subprocess.run([protoc, "-I", os.path.join(root, "proto"), "--descriptor_set_out", str(out),
                    "plutosky/v1/control.proto"], check=True)
    fresh = descriptor_pb2.FileDescriptorSet.FromString(out.read_bytes())
    with open(control.DESCRIPTOR_PATH, "rb") as handle:
        shipped = descriptor_pb2.FileDescriptorSet.FromString(handle.read())
    assert fresh == shipped, "tools/control.desc is stale: run tools/gen_proto.sh"
