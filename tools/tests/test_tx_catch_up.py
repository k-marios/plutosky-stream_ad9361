"""A transmit program that falls behind the board's clock.

Without a time of its own, the transmission goes on a little ahead of the clock. A
burst that was given a time keeps it: what is late is dropped, and the program can
catch up. In both cases the module sends no faster than the sample rate as long as
the stream has its lead, as it does by default from 10 MS/s on.

Runs the module through the SoapySDR Python bindings in a subprocess, against
tools/fake_daemon.py. Skipped when the bindings are not installed.
"""

import json
import os
import subprocess
import sys

import pytest

pytest.importorskip("numpy")
pytest.importorskip("SoapySDR")

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_TIMEOUT_S = 60.0
RATE = 1000000
MS = RATE // 1000
CHUNK_MS = 5
# Late packets that a busy computer may cause by itself. If the module did nothing
# after a pause, all packets that follow would be late, which is at least 600 here.
FEW = 300

CLIENT = r'''
import json, os, subprocess, sys, time
import numpy as np
import SoapySDR as soapy

tools, args, port, duplex, rate, chunk_ms, stream_format, wire, scenario = sys.argv[1:]
sys.path.insert(0, tools)
import control

rate, chunk_ms = int(rate), int(chunk_ms)
device = soapy.Device(args)
for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
    device.setSampleRate(direction, 0, rate)
# Both limits count as the sample rate.
tx = device.setupStream(soapy.SOAPY_SDR_TX, stream_format, [0],
                        {"duplex_tx_rate_limit_sps": "1", "tx_only_rate_limit_sps": "1",
                         "wire": wire})
if int(duplex):
    rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
    device.activateStream(rx)
device.activateStream(tx)
buff = np.zeros(rate, np.complex64)
observer = control.ControlClient("127.0.0.1", int(port), client="observer")

def write(ms, at=None, end=False):
    elems = int(ms * rate / 1000)
    flags = (soapy.SOAPY_SDR_END_BURST if end else 0) | (soapy.SOAPY_SDR_HAS_TIME if at else 0)
    got = device.writeStream(tx, [buff[:elems]], elems, flags, at or 0, 1000000).ret
    assert got == elems, got

def stream(ms):
    for _ in range(int(ms / chunk_ms)):
        write(chunk_ms)

def play(ms):
    """Writes no faster than the samples are played. `due` is when to write next."""
    global due
    for _ in range(int(ms / chunk_ms)):
        time.sleep(max(0, due - time.monotonic()))
        due += chunk_ms / 1000
        write(chunk_ms)

def warm_up():
    """Starting the stream takes a while, which would add to the lead."""
    write(5, end=True)
    time.sleep(0.05)

def report():
    """Waits until the daemon has taken in everything that was sent."""
    before = None
    while True:
        time.sleep(0.05)
        now = observer.request("tx_report")
        if now == before:
            return now
        before = now

def statuses():
    codes = []
    while True:
        status = device.readStreamStatus(tx, 20000)
        if status.ret == soapy.SOAPY_SDR_TIMEOUT:
            return codes
        codes.append(status.ret)

result = {}
exec(scenario)
result["late_reported"] = soapy.SOAPY_SDR_TIME_ERROR in result["statuses"]
result["underflow_reported"] = soapy.SOAPY_SDR_UNDERFLOW in result["statuses"]
result["ticks_per_ms"] = observer.request("get_sample_rate")["tx_ticks_per_sample"] * rate // 1000
print("RESULT " + json.dumps(result), flush=True)
observer.close()
device.closeStream(tx)
if int(duplex):
    device.closeStream(rx)
'''


def run(env, daemon, scenario, duplex=True, stream_format="CF32", wire="cs12"):
    done = subprocess.run([sys.executable, "-u", "-c", CLIENT, TOOLS_DIR, daemon.device_args,
                           str(daemon.port), str(int(duplex)), str(RATE), str(CHUNK_MS),
                           stream_format, wire, scenario],
                          env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          timeout=RUN_TIMEOUT_S)
    assert done.returncode == 0, done.stdout
    line = next(line for line in done.stdout.splitlines() if line.startswith("RESULT "))
    return json.loads(line[len("RESULT "):])


@pytest.mark.parametrize("duplex", [True, False], ids=["with_receive", "transmit_only"])
def test_a_pause_does_not_silence_a_transmission_without_times(soapy_env, daemon, duplex):
    result = run(soapy_env, daemon, """
stream(200)
time.sleep(0.06)
stream(300)
write(chunk_ms, end=True)
result.update(report=report(), statuses=statuses())
""", duplex)
    report = result["report"]
    assert report["late"] < FEW, result
    assert report["samples"] == 505 * MS, result
    # The pause is a gap in the burst, and the program is told.
    assert report["tick_gaps"] >= 1, result
    assert result["underflow_reported"], result


def test_short_pauses_do_not_add_up(soapy_env, daemon):
    result = run(soapy_env, daemon, """
stream(200)
for _ in range(8):
    time.sleep(0.004)
    stream(150)
result.update(report=report(), statuses=statuses())
""")
    # Each one is within the 10 ms of lead the transmission starts with, but all
    # together are not.
    assert result["report"]["late"] < FEW, result


def test_a_transmission_with_too_little_lead_gets_it_back(soapy_env, daemon_with):
    """After the pause at least 2 ms of the lead are left, which looks enough to the
    module. Only the board's reports tell that it is not."""
    result = run(soapy_env, daemon_with("--tx-latency", "5"), """
warm_up()
due = time.monotonic()
play(200)
time.sleep(max(0, due + 0.008 - time.monotonic()))
due += 0.008
play(1000)
write(chunk_ms, end=True)
result.update(report=report(), statuses=statuses())
""")
    assert result["report"]["tick_gaps"] >= 1, result
    assert result["report"]["late"] < 1000, result
    assert result["underflow_reported"], result


@pytest.mark.parametrize("pause_s", [0.0, 0.1])
def test_a_held_sample_stays_with_its_burst(soapy_env, daemon, pause_s):
    result = run(soapy_env, daemon, f"""
got = device.writeStream(tx, [np.zeros(2 * 501, np.int8)], 501, 0, 0, 1000000).ret
assert got == 501, got
time.sleep({pause_s})
device.writeStream(tx, [np.zeros(2, np.int8)], 0, soapy.SOAPY_SDR_END_BURST, 0, 1000000)
result.update(report=report(), statuses=statuses())
""", stream_format="CS8", wire="cs8")
    report = result["report"]
    ticks_per_sample = result["ticks_per_ms"] // MS
    end = report["first_ticks"] + 502 * ticks_per_sample
    assert report["end_of_burst_ticks"] == [end], result


def test_a_burst_with_a_time_keeps_it_after_a_pause(soapy_env, daemon):
    result = run(soapy_env, daemon, """
start = device.getHardwareTime() + 20000000
write(50, at=start)
time.sleep(0.1)
stream(300)
write(chunk_ms, end=True)
result.update(start=start, report=report(), statuses=statuses())
""")
    report = result["report"]
    start_ticks = result["start"] * result["ticks_per_ms"] // 1000000
    assert report["end_of_burst_ticks"][-1:] == [start_ticks + 355 * result["ticks_per_ms"]], result
    # The program was about 30 ms late. The board did not get all of that, but
    # enough to report it.
    assert report["samples"] < 340 * MS, result
    assert 1 <= report["late"] < FEW, result
    assert result["late_reported"], result


def test_two_pauses_within_a_write_do_not_move_it(soapy_env, daemon):
    """The module catches up after each one, although they are over a second apart."""
    result = run(soapy_env, daemon, """
total_ms = 3000
samples = np.zeros(total_ms * rate // 1000, np.complex64)
warm_up()
stops = "sleep 0.6; for i in 1 2; do kill -STOP $0; sleep 0.25; kill -CONT $0; sleep 1.2; done"
stopper = subprocess.Popen(["sh", "-c", stops, str(os.getpid())])
start = device.getHardwareTime() + 30000000
got = device.writeStream(tx, [samples], len(samples),
                         soapy.SOAPY_SDR_HAS_TIME | soapy.SOAPY_SDR_END_BURST, start,
                         10000000).ret
assert got == len(samples), got
stopper.wait()
result.update(start=start, report=report(), statuses=statuses())
""", duplex=False)
    report = result["report"]
    start_ticks = result["start"] * result["ticks_per_ms"] // 1000000
    assert report["end_of_burst_ticks"][-1:] == [start_ticks + 3000 * result["ticks_per_ms"]], result
    # Both made it late.
    assert report["samples"] < 2800 * MS, result
    assert result["late_reported"], result


def test_the_end_of_a_late_burst_is_sent(soapy_env, daemon):
    result = run(soapy_env, daemon, """
start = device.getHardwareTime() + 20000000
write(20, at=start)
time.sleep(0.2)
write(20, end=True)
result.update(start=start, report=report(), statuses=statuses())
""")
    start_ticks = result["start"] * result["ticks_per_ms"] // 1000000
    ends = result["report"]["end_of_burst_ticks"]
    assert ends == [start_ticks + 40 * result["ticks_per_ms"]], result


def test_a_program_that_times_every_write_catches_up(soapy_env, daemon):
    result = run(soapy_env, daemon, """
start = at = device.getHardwareTime() + 20000000
for i in range(80):
    write(chunk_ms, at=at, end=i == 79)
    at += chunk_ms * 1000000
    if i == 19:
        time.sleep(0.1)
result.update(start=start, report=report(), statuses=statuses())
""")
    report = result["report"]
    start_ticks = result["start"] * result["ticks_per_ms"] // 1000000
    assert report["end_of_burst_ticks"][-1:] == [start_ticks + 400 * result["ticks_per_ms"]], result
    assert report["samples"] < 385 * MS, result
    assert 1 <= report["late"] < FEW, result
    assert result["late_reported"], result


def test_a_program_that_times_some_writes_keeps_their_times(soapy_env, daemon):
    result = run(soapy_env, daemon, """
def play_timed(ms):
    global at, due
    for _ in range(int(ms / 5)):
        time.sleep(max(0, due - time.monotonic()))
        due += 0.005
        write(1, at=at)
        write(4)
        at += 5000000

at = device.getHardwareTime() + 20000000
due = time.monotonic()
play_timed(100)
time.sleep(0.1)
due += 0.1
play_timed(20)
before = report()
play_timed(1500)
result.update(before=before, report=report(), statuses=statuses())
""")
    # All of it is late from the pause on, and none of it plays at another time.
    before, after = result["before"], result["report"]
    assert after["packets"] > before["packets"], result
    assert after["packets"] - before["packets"] == after["late"] - before["late"], result
    assert result["late_reported"], result


@pytest.mark.parametrize("latency_ms, write_ms, pause_ms", [
    (0, 5, 100),
    # The module catches up within each write, but the next one is late again.
    (0, 20, 28),
    (0, 200, 28),
    # Only the board can tell that the writes are late.
    (5, 5, 18),
])
def test_a_burst_with_a_time_that_stays_late_goes_on_without_it(soapy_env, daemon_with, latency_ms,
                                                                write_ms, pause_ms):
    """The program makes its samples no faster than they are played, so it can never
    make up for the pause."""
    result = run(soapy_env, daemon_with("--tx-latency", str(latency_ms)), f"""
chunk_ms = {write_ms}
warm_up()
start = device.getHardwareTime() + 20000000
due = time.monotonic() + chunk_ms / 1000
write(chunk_ms, at=start)
play(100)
time.sleep(max(0, due + {pause_ms} / 1000 - time.monotonic()))
due += {pause_ms} / 1000
play(400)
# The module keeps the newest statuses only.
early = [device.readStreamStatus(tx, 0).ret for _ in range(64)]
result.update(during=observer.request("tx_report"))
# The module gives the times up after a second of late reports in a row. On a busy
# computer one can be missing, and the second starts again.
play(2500)
before = report()
due += 0.1
play(400)
result.update(before=before, report=report(), statuses=early + statuses())
""")
    if pause_ms == 100:
        # It keeps its times for a second.
        assert result["during"]["samples"] < 200 * MS, result
    after = result["report"]
    # All 880 packets would be late, or most of them not sent. One hiccup makes more
    # than 200 late: the module waits for 100 ms before it trusts new reports.
    assert after["late"] - result["before"]["late"] < 2 * FEW, result
    assert after["samples"] - result["before"]["samples"] == 400 * MS, result
    assert result["late_reported"], result
