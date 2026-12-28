import json
import os
import subprocess
import sys
import types

import numpy as np
import pytest

import control
import rx_delay_measure
from rx_delay_measure import (applied_offset_ns, B200_4SPS_DELAY_NS, current_offset_ns, delay_ns,
                              locate_burst, make_burst, recommended_offset_ns, split_outliers,
                              Window)

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "rx_delay_measure.py")
RATE_HZ = 1625e3 / 6 * 4
DEVICE_DELAY_SAMPLES = 91
NOISE_SEED = 7


def received(burst, at, total=8192, gain=0.01, noise=0.001):
    """burst delayed by a possibly fractional number of samples, scaled, in noise."""
    padded = np.zeros(total, dtype=np.complex128)
    padded[: len(burst)] = burst
    freqs = np.fft.fftfreq(total)
    shifted = np.fft.ifft(np.fft.fft(padded) * np.exp(-2j * np.pi * freqs * at))
    rng = np.random.default_rng(NOISE_SEED)
    hiss = noise * (rng.standard_normal(total) + 1j * rng.standard_normal(total))
    return (gain * shifted + hiss).astype(np.complex64)


@pytest.mark.parametrize("at", [0.0, 25.0, 1000.0, 1000.25, 1000.5, 2500.8])
def test_locates_whole_and_fractional_delays(at):
    burst = make_burst()
    index, ratio = locate_burst(received(burst, at), burst)
    assert index == pytest.approx(at, abs=0.1)
    assert ratio > 50


def test_noise_alone_gives_a_weak_peak():
    burst = make_burst()
    index, ratio = locate_burst(received(burst, 1000.0, gain=0.0), burst)
    assert ratio < 8


def test_burst_is_repeatable_and_scaled():
    assert np.array_equal(make_burst(), make_burst())
    assert np.max(np.abs(make_burst())) == pytest.approx(0.5, rel=1e-6)


def test_delay_is_receive_time_of_burst_minus_transmit_time():
    window_start = 1000
    tx_tick = window_start + 10
    assert delay_ns(window_start, 10.0, tx_tick, RATE_HZ) == pytest.approx(0.0)
    assert delay_ns(window_start, 110.5, tx_tick, RATE_HZ) == pytest.approx(100.5 / RATE_HZ * 1e9)


def test_delay_keeps_sub_sample_precision_at_large_timestamps():
    huge = 2 ** 60
    delay = delay_ns(huge - 10833, 10833 + 90.25, huge, RATE_HZ)
    assert delay == pytest.approx(90.25 / RATE_HZ * 1e9, abs=0.01)


def test_reads_current_offset_from_device_args():
    assert current_offset_ns("type=soapy,driver=plutosky,hardware=B200") == 0
    assert current_offset_ns("type=soapy,rx_time_offset_ns=30000,hardware=B200") == 30000
    assert current_offset_ns("rx_time_offset_ns=-1200") == -1200


def test_recommendation_is_device_delay_minus_reference():
    assert recommended_offset_ns(91846, B200_4SPS_DELAY_NS, 0) == 30000
    # Measured with 30 us already applied: the device delay is unchanged.
    assert recommended_offset_ns(61846, B200_4SPS_DELAY_NS, 30000) == 30000
    assert recommended_offset_ns(50000, B200_4SPS_DELAY_NS, 0) == -11846


def test_outliers_far_from_the_median_are_dropped():
    delays = [83900.0, 84100.0, 83923.0, 237823000.0, 84500.0, -5000000.0]
    kept, rejected = split_outliers(delays, 1846.0)
    assert sorted(kept) == [83900.0, 83923.0, 84100.0, 84500.0]
    assert sorted(rejected) == [-5000000.0, 237823000.0]


def test_consistent_runs_keep_everything():
    kept, rejected = split_outliers([100.0, 200.0, 300.0], 1846.0)
    assert kept == [100.0, 200.0, 300.0]
    assert rejected == []


def chunk(tick, length):
    return np.arange(tick, tick + length).astype(np.complex64)


def test_window_discards_chunks_before_it_and_fills_from_overlaps():
    window = Window(1000, 300)
    assert not window.add(0, chunk(0, 500))
    assert not window.add(500, chunk(500, 600))
    assert window.add(1100, chunk(1100, 300))
    assert window.complete
    assert np.array_equal(window.samples.real, np.arange(1000, 1300))


def test_window_ends_when_a_chunk_reaches_its_end():
    window = Window(1000, 300)
    assert not window.add(900, chunk(900, 200))
    assert window.add(1100, chunk(1100, 200))
    assert window.complete


def test_window_reports_a_gap_inside_it():
    window = Window(1000, 300)
    window.add(950, chunk(950, 100))
    assert window.add(1150, chunk(1150, 200))
    assert not window.complete


@pytest.mark.parametrize("offset, rate, samples", [
    (0, RATE_HZ, 0), (31000, RATE_HZ, 34), (-1200, RATE_HZ, -1), (-5000, RATE_HZ, -5),
    (400, RATE_HZ, 0), (2500, 1e6, 3), (-2500, 1e6, -3)])
def test_the_module_applies_an_offset_in_whole_samples(offset, rate, samples):
    assert applied_offset_ns(offset, rate) == pytest.approx(samples / rate * 1e9)


class LoopbackDevice:
    """A radio with TX wired to RX, whose module shifts the receive times as ours does."""

    def __init__(self, args):
        self.shift = round(applied_offset_ns(current_offset_ns(args), RATE_HZ) * RATE_HZ / 1e9)
        self.tick = 0
        self.burst = None

    def getSampleRate(self, direction, channel):
        return RATE_HZ

    def getHardwareTime(self):
        return round(self.tick / RATE_HZ * 1e9)

    def getGain(self, direction, channel):
        return 30.0

    def setupStream(self, direction, fmt, channels):
        return direction

    def readStreamStatus(self, stream, timeoutUs):
        return types.SimpleNamespace(ret=soapy_module().SOAPY_SDR_TIMEOUT)

    def writeStream(self, stream, buffers, count, flags, time_ns, timeout):
        self.burst = (round(time_ns * RATE_HZ / 1e9) + DEVICE_DELAY_SAMPLES, buffers[0])
        return types.SimpleNamespace(ret=count)

    def readStream(self, stream, buffers, count, timeoutUs):
        start, burst = self.burst
        for n in range(count):
            at = self.tick + n - start
            buffers[0][n] = burst[at] if 0 <= at < len(burst) else 0.0
        stamp = round((self.tick - self.shift) / RATE_HZ * 1e9)
        self.tick += count
        return types.SimpleNamespace(ret=count, flags=soapy_module().SOAPY_SDR_HAS_TIME,
                                     timeNs=stamp)

    def __getattr__(self, name):
        return lambda *args: None


def soapy_module():
    return types.SimpleNamespace(
        SOAPY_SDR_RX=1, SOAPY_SDR_TX=0, SOAPY_SDR_CF32="CF32", SOAPY_SDR_HAS_TIME=4,
        SOAPY_SDR_END_BURST=2, SOAPY_SDR_TIMEOUT=-1, SOAPY_SDR_OVERFLOW=-4,
        SOAPY_SDR_TIME_ERROR=-6, Device=LoopbackDevice,
        timeNsToTicks=lambda ns, rate: round(ns * rate / 1e9),
        ticksToTimeNs=lambda ticks, rate: round(ticks / rate * 1e9))


@pytest.mark.parametrize("offset", [0, 30000, -5000, 1200])
def test_the_recommendation_is_the_same_whatever_offset_it_replaces(monkeypatch, capsys, offset):
    monkeypatch.setitem(sys.modules, "SoapySDR", soapy_module())
    rx_delay_measure.main(["--args", f"driver=plutosky,rx_time_offset_ns={offset}",
                           "--repeats", "1", "--json"])
    result = json.loads(capsys.readouterr().out)
    device_delay = DEVICE_DELAY_SAMPLES / RATE_HZ * 1e9
    assert result["device_delay_ns"] == pytest.approx(device_delay, abs=0.2)
    assert result["rx_time_offset_ns"] == round(device_delay - B200_4SPS_DELAY_NS)
    assert result["current_rx_time_offset_ns"] == offset
    assert result["applied_rx_time_offset_ns"] == pytest.approx(
        applied_offset_ns(offset, RATE_HZ), abs=0.1)


def test_the_receive_gain_asked_for_is_the_one_in_use(daemon_with, soapy_env):
    pytest.importorskip("SoapySDR")
    # A board that nobody has used yet runs its automatic gain control.
    daemon = daemon_with()
    run = subprocess.run(
        [sys.executable, TOOL, "--args",
         f"driver=plutosky,addr={daemon.addr},port={daemon.port}", "--repeats", "1",
         "--rx-gain", "55"], env=soapy_env, capture_output=True, text=True)
    # Nothing connects the fake's TX to its RX.
    assert "no run found the burst" in run.stderr
    assert "receive gain        55 dB, manual, and it stays so after the run" in run.stderr
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        assert client.request("get_gain", dir="rx", chan=0)["db"] == 55.0
