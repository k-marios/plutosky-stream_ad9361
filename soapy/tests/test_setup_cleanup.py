"""Stream set-up failures clean up their host socket and daemon stream."""

import os
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_session_recovery import FakeDaemon, free_port


def fd_count():
    return len(os.listdir("/proc/self/fd"))


def test_a_tx_setup_refusal_does_not_leak_a_socket(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("counting descriptors needs /proc")
    port = free_port()
    daemon = FakeDaemon(port, str(tmp_path / "fake_daemon.log"))
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        # Make the daemon replace the TX rate, so open_stream refuses the
        # transmit stream after setupStream has created its host socket.
        device.setSampleRate(soapy.SOAPY_SDR_TX, 0, 10000000)
        device.setSampleRate(soapy.SOAPY_SDR_RX, 0, 4000000)
        with pytest.raises(RuntimeError):
            device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])
        before = fd_count()
        for _ in range(20):
            with pytest.raises(RuntimeError):
                device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])
        assert fd_count() == before
        del device
    finally:
        daemon.stop()


# One sample more than fits the MTU, part of a bfp8 block, and a cs8 packet that
# no write can fill exactly.
@pytest.mark.parametrize("wire,samples", [("cs12", 482), ("bfp8", 17), ("cs8", 1)])
def test_a_packet_size_that_is_not_possible_closes_the_daemon_stream(tmp_path, wire, samples):
    soapy = pytest.importorskip("SoapySDR")
    port = free_port()
    log_path = str(tmp_path / "fake_daemon.log")
    daemon = FakeDaemon(port, log_path, "--samples-per-packet", str(samples))
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        before = fd_count() if os.path.isdir("/proc/self/fd") else None
        with pytest.raises(RuntimeError, match="packet size of %d samples" % samples):
            device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0], {"wire": wire})
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            text = daemon.text()
            if "open_stream" in text and "close_stream" in text:
                break
            time.sleep(0.05)
        text = daemon.text()
        assert "open_stream" in text
        assert "close_stream" in text
        if before is not None:
            assert fd_count() == before
        del device
    finally:
        daemon.stop()


@pytest.mark.parametrize("direction", ["SOAPY_SDR_RX", "SOAPY_SDR_TX"])
def test_channels_out_of_order_or_repeated_are_refused(tmp_path, direction):
    # Channel 0 comes first in every packet, so its samples would be taken for
    # those of channel 1.
    soapy = pytest.importorskip("SoapySDR")
    port = free_port()
    daemon = FakeDaemon(port, str(tmp_path / "fake_daemon.log"))
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        for channels in ([1, 0], [0, 0], [1, 1]):
            with pytest.raises(RuntimeError, match="ascending order"):
                device.setupStream(getattr(soapy, direction), soapy.SOAPY_SDR_CF32, channels)
        assert "open_stream" not in daemon.text()
        for channels in ([], [0], [1], [0, 1]):
            device.closeStream(
                device.setupStream(getattr(soapy, direction), soapy.SOAPY_SDR_CF32, channels))
        assert daemon.text().count("close_stream") == 4
        del device
    finally:
        daemon.stop()
