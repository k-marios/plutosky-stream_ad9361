"""Numeric device arguments and probe options reject invalid input, and the probe
uses the options it is given and reports what went wrong."""

import os
import pathlib
import re
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_session_recovery import FakeDaemon, ROOT, free_port

PROBE = ROOT / "soapy" / "build" / "plutosky_probe"


def probe_env():
    env = dict(os.environ)
    build = str(ROOT / "soapy" / "build")
    env.setdefault("SOAPY_SDR_PLUGIN_PATH", build)
    env.setdefault("SOAPY_SDR_ROOT", build)
    return env


def run_probe(*args):
    assert PROBE.exists(), PROBE
    return subprocess.run([str(PROBE)] + list(args), env=probe_env(), capture_output=True,
                          text=True, timeout=30)


def test_device_arguments_reject_invalid_ports():
    soapy = pytest.importorskip("SoapySDR")
    for args, what in (
            ("driver=plutosky,addr=127.0.0.1,port=abc", "invalid port"),
            ("driver=plutosky,addr=127.0.0.1,port=70000", "invalid port"),
            ("driver=plutosky,addr=127.0.0.1,port=0", "invalid port"),
            ("driver=plutosky,discovery_port=abc", "invalid discovery_port"),
            ("driver=plutosky,discovery_port=70000", "invalid discovery_port")):
        with pytest.raises(RuntimeError, match=what):
            soapy.Device(args)
    # Enumeration treats an invalid port as no match rather than throwing.
    assert not soapy.Device.enumerate("driver=plutosky,addr=127.0.0.1,port=abc")


def test_probe_rejects_non_numeric_options():
    for args, what in (
            (("--probe", "--args=driver=plutosky,addr=127.0.0.1,port=abc"), "invalid port"),
            (("--probe", "--args=driver=plutosky,discovery_port=abc"), "invalid discovery_port")):
        completed = run_probe(*args)
        assert completed.returncode != 0
        assert what in completed.stderr
    completed = run_probe("--probe", "--log=abc")
    assert completed.returncode != 0
    assert "invalid --log" in completed.stderr


def test_probe_rejects_invalid_numeric_choices(tmp_path):
    port = free_port()
    daemon = FakeDaemon(port, str(tmp_path / "fake_daemon.log"))
    args = "driver=plutosky,addr=127.0.0.1,port=%d" % port
    try:
        for options, what in (
                (("--rate", "--secs=abc"), "invalid --secs"),
                (("--rate", "--secs=0"), "--secs must be positive"),
                (("--rate", "--rate=abc"), "invalid --rate"),
                (("--rate", "--freq=abc"), "invalid --freq"),
                (("--rate", "--channels=0,abc"), "invalid channel"),
                (("--rate", "--read=abc"), "invalid --read"),
                (("--tx", "--burst=abc"), "invalid --burst"),
                (("--tx", "--bursts=0"), "invalid --bursts"),
                (("--tx", "--at=abc"), "invalid --at"),
                (("--duplex", "--secs=abc"), "invalid --secs"),
                (("--duplex", "--tx-only=yes"), "invalid --tx-only"),
                (("--duplex", "--channels="), "invalid channel"),
                (("--duplex", "--channels=2"), "no channel 2: the board has 2"),
                (("--duplex", "--deadline_grace=abc"), "invalid --deadline_grace")):
            completed = run_probe(*(list(options) + ["--args=" + args]))
            assert completed.returncode != 0
            assert what in completed.stderr, completed.stderr
    finally:
        daemon.stop()


def test_probe_refuses_what_it_would_otherwise_ignore():
    # Nothing listens there, so that a probe which does not refuse reaches no board.
    nowhere = "--args=driver=plutosky,addr=127.0.0.1,port=%d" % free_port()
    for args, what in (
            (("--duplex", "--chanels=0,1"), "--duplex has no option --chanels"),
            (("--probe", "--channels=0,1"), "--probe has no option --channels"),
            (("--rate", "--tx_rate=1000000"), "--rate has no option --tx_rate"),
            (("--rate", "--duplex_tx_rate_limit_sps=1"), "--rate has no option --duplex_tx"),
            (("--tx", "--rx_queue=7"), "--tx has no option --rx_queue"),
            (("--duplex", "--secs", "1"), "--secs needs a value"),
            (("--tx", "--rate"), "second mode after --tx"),
            (("--duplex", "secs=1"), "\"secs=1\" is no option")):
        completed = run_probe(nowhere, *args)
        assert completed.returncode == 2
        assert what in completed.stderr


@pytest.mark.parametrize("args,reason", [
    ((), "no mode is given"),
    (("--rate=1000000",), "no mode is given"),
    (("--recieve",), "there is no mode --recieve")])
def test_probe_says_why_it_shows_its_usage(args, reason):
    completed = run_probe(*args)
    assert completed.returncode == 2
    assert completed.stderr.startswith("plutosky_probe: %s\n\nusage: " % reason)


def test_probe_help_lists_the_options_of_every_mode():
    for args in (("--help",), ("-h",), ("--duplex", "--help")):
        completed = run_probe(*args)
        assert completed.returncode == 0
        for option in ("--find", "--read", "--bursts", "--tx-only", "--channels", "--rx_queue",
                       "--tx_only_rate_limit_sps"):
            assert option in completed.stdout


@pytest.mark.parametrize("channels", ["0", "1", "0,1"])
def test_probe_duplex_uses_the_channels_it_is_given(tmp_path, channels):
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"))
    try:
        completed = run_probe("--duplex", "--channels=" + channels, "--rate=1000000",
                              "--secs=0.1", "--at=0.3",
                              "--args=driver=plutosky,addr=127.0.0.1,port=%d" % daemon.port)
        result = completed.stdout.splitlines()[-1]
        assert re.search(r"RESULT rx_elems=[1-9]", result), completed.stdout + completed.stderr
        assert result.endswith(" channels=" + channels)
        opened = re.findall(r"open_stream \d+ (\w+) cs12 chans=(\S+)", daemon.text())
        assert sorted(opened) == [("rx", channels), ("tx", channels)]
    finally:
        daemon.stop()


@pytest.mark.parametrize("direction,use", [("SOAPY_SDR_RX", "receive"),
                                           ("SOAPY_SDR_TX", "transmit")])
def test_streams_reject_a_board_address_that_is_not_ipv4(tmp_path, direction, use):
    soapy = pytest.importorskip("SoapySDR")
    port = free_port()
    daemon = FakeDaemon(port, str(tmp_path / "fake_daemon.log"))
    try:
        # The control connection resolves the name, so the device opens.
        device = soapy.Device("driver=plutosky,addr=localhost,port=%d" % port)
        with pytest.raises(RuntimeError,
                           match="invalid board address for %s: localhost" % use):
            device.setupStream(getattr(soapy, direction), "CF32")
    finally:
        daemon.stop()


def test_probe_transmits_on_the_frequency_it_is_given(tmp_path):
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"))
    args = "--args=driver=plutosky,addr=127.0.0.1,port=%d" % daemon.port
    try:
        for channels in ("0", "0,1"):
            frequency = 433000000 + len(channels)
            completed = run_probe("--tx", "--freq=%d" % frequency, "--bursts=1",
                                  "--channels=" + channels, args)
            assert completed.returncode == 0, completed.stdout + completed.stderr
            found = re.findall(r"frequency: (\d+) Hz", run_probe("--probe", args).stdout)
            # Two receive channels, which stay where they were, then two of transmit.
            tuned = [str(frequency)] * len(channels.split(","))
            assert found[:2] == ["900000000"] * 2
            assert found[2:2 + len(tuned)] == tuned
    finally:
        daemon.stop()


def test_the_figures_of_each_burst_are_for_debugging(tmp_path):
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"))
    args = "--args=driver=plutosky,addr=127.0.0.1,port=%d" % daemon.port
    try:
        for options, lines in (((), 0), (("--log=7",), 2)):
            completed = run_probe("--tx", "--bursts=2", args, *options)
            assert completed.returncode == 0, completed.stdout + completed.stderr
            assert (completed.stdout + completed.stderr).count("TX burst samples=") == lines
    finally:
        daemon.stop()


def test_probe_reports_a_receive_stream_that_broke(tmp_path):
    # The stream stops on its own after half a second.
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"), "--fail-after", "500")
    args = "--args=driver=plutosky,addr=127.0.0.1,port=%d" % daemon.port
    try:
        for expected in (1, 0):
            completed = run_probe("--rate", "--secs=2" if expected else "--secs=0.2", args)
            result = completed.stdout.splitlines()[-1]
            assert re.search(r"RESULT elems=[1-9]", result), completed.stdout
            assert result.endswith(" errors=%d" % expected)
            assert completed.returncode == expected
    finally:
        daemon.stop()
