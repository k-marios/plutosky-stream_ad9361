"""The receive socket accepts VITA frames only from the board and its data port."""

import pathlib
import re
import socket
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_session_recovery import FakeDaemon, ROOT, free_port

sys.path.insert(0, str(ROOT / "tools"))
import vita

OPEN_STREAM = re.compile(r"open_stream (\d+) rx .* port=(\d+)")
LEARNED_HOST = re.compile(r"stream \d+ learned host 127\.0\.0\.1:(\d+)")
INJECTED_AMPLITUDE = 0.9
FILTER_LOG_MARKER = "dropped a frame from"


@pytest.fixture
def soapy_logs():
    soapy = pytest.importorskip("SoapySDR")
    logs = []

    def handler(level, message):
        logs.append((level, message))

    soapy.registerLogHandler(handler)
    try:
        yield soapy, logs
    finally:
        soapy.registerLogHandler(None)


def filter_logs(logs):
    return [(level, message) for level, message in logs if FILTER_LOG_MARKER in message]


def wait_for_filter_logs(logs, count, timeout_s=2.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        matches = filter_logs(logs)
        if len(matches) >= count:
            return matches
        time.sleep(0.02)
    return filter_logs(logs)


def wait_for_stream(log_path, timeout_s=5.0):
    deadline = time.monotonic() + timeout_s
    stream_id = data_port = host_port = None
    while time.monotonic() < deadline:
        with open(log_path) as handle:
            text = handle.read()
        opened = OPEN_STREAM.search(text)
        learned = LEARNED_HOST.search(text)
        if opened and learned:
            stream_id = int(opened.group(1))
            data_port = int(opened.group(2))
            host_port = int(learned.group(1))
            break
        time.sleep(0.05)
    assert stream_id is not None, "fake daemon did not report the open RX stream"
    return stream_id, data_port, host_port


def read_max_amplitude(device, soapy, rx, seconds):
    np = pytest.importorskip("numpy")
    buffer = np.zeros(512, dtype=np.complex64)
    deadline = time.monotonic() + seconds
    reads = 0
    peak = 0.0
    while time.monotonic() < deadline:
        result = device.readStream(rx, [buffer], len(buffer), timeoutUs=100000)
        if result.ret > 0:
            reads += 1
            peak = max(peak, float(np.max(np.abs(buffer[:result.ret]))))
    return reads, peak


def test_receive_ignores_frames_not_from_the_board_data_port(tmp_path, soapy_logs):
    soapy, logs = soapy_logs
    port = free_port()
    log_path = str(tmp_path / "fake_daemon.log")
    daemon = FakeDaemon(port, log_path)
    device = rx = None
    sockets = []
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        stream_id, data_port, host_port = wait_for_stream(log_path)

        # Normal board traffic arrives from 127.0.0.1:data_port.
        reads, peak = read_max_amplitude(device, soapy, rx, 0.2)
        assert reads > 0
        assert peak < INJECTED_AMPLITUDE

        # A full-scale frame from another loopback address, and one from the
        # board's address but a different source port, must both be ignored.
        samples = [(vita.SAMPLE_MAX, vita.SAMPLE_MIN)] * 32
        packet = vita.build_packet(stream_id, vita.PACKET_CLASS_CS12, 7,
                                   0x0102030405060708, vita.pack_cs12(samples))
        wrong_ip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            wrong_ip.bind(("127.0.0.2", 0))
            sockets.append(wrong_ip)
        except OSError:
            wrong_ip.close()
            wrong_ip = None
        wrong_port = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        while True:
            wrong_port.bind(("127.0.0.1", 0))
            if wrong_port.getsockname()[1] != data_port:
                break
            wrong_port.close()
            wrong_port = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sockets.append(wrong_port)
        for sock in (wrong_ip, wrong_port):
            if sock is None:
                continue
            for _ in range(20):
                sock.sendto(packet, ("127.0.0.1", host_port))

        reads, peak = read_max_amplitude(device, soapy, rx, 0.4)
        assert reads > 0
        assert peak < INJECTED_AMPLITUDE
        # The rejected sources above were all dropped, but only the first
        # rejection for the stream was logged.
        warnings = wait_for_filter_logs(logs, 1)
        assert len(warnings) == 1, warnings
        assert "data port %d" % data_port in warnings[0][1]
    finally:
        for sock in sockets:
            sock.close()
        if device is not None:
            if rx is not None:
                device.closeStream(rx)
            del device
        daemon.stop()


@pytest.mark.parametrize("mismatch", ["address", "port"])
def test_first_rejected_source_is_logged_once_per_stream(tmp_path, soapy_logs, mismatch):
    soapy, logs = soapy_logs
    port = free_port()
    log_path = str(tmp_path / "fake_daemon.log")
    daemon = FakeDaemon(port, log_path)
    device = rx = None
    sockets = []
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        stream_id, data_port, host_port = wait_for_stream(log_path)

        if mismatch == "address":
            source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sockets.append(source)
            try:
                source.bind(("127.0.0.2", 0))
            except OSError:
                pytest.skip("cannot bind an alternate loopback address")
        else:
            while True:
                source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                source.bind(("127.0.0.1", 0))
                if source.getsockname()[1] != data_port:
                    sockets.append(source)
                    break
                source.close()
        observed = "%s:%d" % source.getsockname()

        def frame_for(stream):
            samples = [(vita.SAMPLE_MAX, vita.SAMPLE_MIN)] * 32
            return vita.build_packet(stream, vita.PACKET_CLASS_CS12, 7,
                                     0x0102030405060708, vita.pack_cs12(samples))

        # A frame from a rejected source with no registered stream is silent.
        source.sendto(frame_for(stream_id + 1), ("127.0.0.1", host_port))
        time.sleep(0.2)
        assert filter_logs(logs) == []

        packet = frame_for(stream_id)
        for _ in range(20):
            source.sendto(packet, ("127.0.0.1", host_port))
        warnings = wait_for_filter_logs(logs, 1)
        assert len(warnings) == 1, warnings
        level, message = warnings[0]
        assert level == soapy.SOAPY_SDR_WARNING
        assert "RX stream %d" % stream_id in message
        assert "data port %d" % data_port in message
        assert observed in message
        assert "expected the board at 127.0.0.1:%d" % data_port in message

        # Later frames from the rejected source stay quiet for this stream.
        for _ in range(20):
            source.sendto(packet, ("127.0.0.1", host_port))
        time.sleep(0.2)
        assert len(filter_logs(logs)) == 1
    finally:
        for sock in sockets:
            sock.close()
        if device is not None:
            if rx is not None:
                device.closeStream(rx)
            del device
        daemon.stop()
