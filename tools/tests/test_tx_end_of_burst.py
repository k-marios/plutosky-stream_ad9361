"""Ending a transmit burst whose samples are already written.

A write of no samples with SOAPY_SDR_END_BURST ends the open burst with an empty
packet stamped at the tick after its last sample. So does deactivating the
stream while samples are queued: SoapyUHD turns the empty end-of-burst send of a
UHD application into a deactivation, without a write.

Runs the module through the SoapySDR Python bindings in a subprocess, against
tools/fake_daemon.py. Skipped when the bindings are not installed.
"""

import json
import os
import subprocess
import sys

import pytest

import control
import vita

pytest.importorskip("numpy")
pytest.importorskip("SoapySDR")

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_TIMEOUT_S = 60.0
# How many packets the board reads ahead of the one it is playing.
BUFFERED_PACKETS = 128
MTU = 1500
WIRES = ("cs12", "cs8", "bfp8")
# Not a whole number of bfp8 blocks, so the last block is padded.
BURST_ELEMS = 20010
BFP8_BLOCK_SAMPLES = 16
SECOND_BURST_MS = 100
# Longer than the 1 s without writes after which the module stops the stream,
# plus the half second it then stays parked.
STARVE_S = 2.5

# Runs a list of steps on one transmit stream and prints what each returned.
# Write times are milliseconds after a start 200 ms ahead of the board's clock,
# so a slow host does not make a burst late.
CLIENT = r'''
import json, subprocess, sys, threading, time
import numpy as np
import SoapySDR as soapy

# In a process of its own, as another program is.
OTHER_CLIENT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import control
with control.ControlClient(sys.argv[2], int(sys.argv[3]), client="other") as client:
    client.request(sys.argv[4], **json.loads(sys.argv[5]))
"""

device = soapy.Device(sys.argv[1])
case = json.loads(sys.argv[2])
for direction, hz in case["rates"]:
    device.setSampleRate(soapy.SOAPY_SDR_RX if direction == "rx" else soapy.SOAPY_SDR_TX, 0, hz)
LEAD_NS = 200000000
written = 0

def open_stream():
    """Opens and activates a stream. The start is 200 ms from then."""
    global tx, start
    tx = device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, case["chans"],
                            {"wire": case["wire"]})
    device.activateStream(tx)
    start = device.getHardwareTime() + LEAD_NS

def write(elems, end=False, at_ms=None):
    """Writes the next samples of a pattern that every wire format but cs8 keeps
    exactly."""
    global written
    n = np.arange(written, written + max(elems, 1))
    buffs = [((n % 101 + 1) / 2048 + 1j * (n % 97 - 120 * chan) / 2048).astype(np.complex64)
             for chan in case["chans"]]
    written += elems
    flags = soapy.SOAPY_SDR_END_BURST if end else 0
    when = 0
    if at_ms is not None:
        flags |= soapy.SOAPY_SDR_HAS_TIME
        when = start + int(at_ms * 1000000)
    return device.writeStream(tx, buffs, elems, flags, when, 1000000).ret

def burst_ack(within_s=None):
    """Nanoseconds from the start to the end the next burst ack reports. Skips
    acks further from the start than within_s."""
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        status = device.readStreamStatus(tx, 100000)
        if status.ret == 0 and status.flags & soapy.SOAPY_SDR_END_BURST:
            if within_s is None or abs(status.timeNs - start) < within_s * 1000000000:
                return status.timeNs - start
    return None

def activate(at_ms=None):
    if at_ms is None:
        return device.activateStream(tx)
    return device.activateStream(tx, soapy.SOAPY_SDR_HAS_TIME, start + int(at_ms * 1000000))

def set_time(seconds):
    """Sets the board's clock and moves the start to 200 ms after that."""
    global start
    device.setHardwareTime(int(seconds * 1000000000))
    start = int(seconds * 1000000000) + LEAD_NS

def step_time(ms):
    """Moves the board's clock by a little, and the start with it."""
    global start
    device.setHardwareTime(device.getHardwareTime() + int(ms * 1000000))
    start += int(ms * 1000000)

def near(end_ms, left_ms, name, *args):
    """Runs a step when left_ms are left until end_ms after the start. Returns how
    many ms too late the step was over, had it taken no time."""
    at = start + int((end_ms - left_ms) * 1000000)
    now = device.getHardwareTime()
    while now < at:
        now = device.getHardwareTime()
    began = time.monotonic()
    steps[name](*args)
    return (now - at) / 1000000 + (time.monotonic() - began) * 1000

def write_in_step(seconds):
    """Writes with 60 ms of lead for that long, and returns how many writes
    failed."""
    failed = 0
    at = device.getHardwareTime() + 60000000
    until = at + int(seconds * 1000000000)
    buffs = [np.zeros(BLOCK, np.complex64) for _ in case["chans"]]
    while at < until:
        time.sleep(max(0, at - 60000000 - device.getHardwareTime()) / 1000000000)
        if device.writeStream(tx, buffs, BLOCK, soapy.SOAPY_SDR_HAS_TIME | soapy.SOAPY_SDR_END_BURST,
                              at, 100000).ret != BLOCK:
            failed += 1
        at += BLOCK * 1000000000 // int(device.getSampleRate(soapy.SOAPY_SDR_TX, 0))
    return failed

BLOCK = 5000

def stream_error():
    """Whether the stream reports an error."""
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if device.readStreamStatus(tx, 100000).ret == soapy.SOAPY_SDR_STREAM_ERROR:
            return True
    return False

def succeeds(name, *args):
    """Runs a step that may raise, and returns whether it did not."""
    try:
        steps[name](*args)
    except RuntimeError:
        return False
    return True

def seconds_for(name, *args):
    began = time.monotonic()
    steps[name](*args)
    return time.monotonic() - began

def abort_write(elems, at_ms):
    """Deactivates during a write on another thread that is held up by a full
    window, and returns the seconds until both are over."""
    writer = threading.Thread(target=write, args=(elems, False, at_ms))
    writer.start()
    time.sleep(0.2)
    began = time.monotonic()
    device.deactivateStream(tx)
    writer.join()
    return time.monotonic() - began

def other_client(op, args):
    """Has another client send a request, which takes control of the radio."""
    subprocess.run([sys.executable, "-c", OTHER_CLIENT, *case["control"], op, json.dumps(args)],
                   check=True)

def set_rate(hz):
    """Sets both sample rates and moves the start to 200 ms from now."""
    global start
    for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
        device.setSampleRate(direction, 0, hz)
    start = device.getHardwareTime() + LEAD_NS

def rx_rate(hz):
    device.setSampleRate(soapy.SOAPY_SDR_RX, 0, hz)

def receive(hz, refused_hz=None):
    """Starts receive the way an application does that sets the rate first, and
    returns whether samples arrive and it stops. Setting refused_hz meanwhile must
    fail."""
    rx_rate(hz)
    rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
    device.activateStream(rx)
    got = device.readStream(rx, [np.zeros(1000, np.complex64)], 1000, timeoutUs=1000000).ret
    if refused_hz is not None and succeeds("rx_rate", refused_hz):
        got = 0
    stopped = device.deactivateStream(rx)
    device.closeStream(rx)
    return got > 0 and stopped == 0

def activate_during_rx_rate(hz):
    """Activates while another thread changes the receive rate, which the daemon
    has begun but not carried out."""
    change = threading.Thread(target=rx_rate, args=(hz,))
    change.start()
    time.sleep(0.1)
    activate()
    change.join()

def receive_during_rx_rate(hz):
    """Activates receive while another thread changes the rate, for which it first
    waits for the queued bursts of the deactivated stream. Returns whether the
    change succeeds and samples arrive."""
    rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
    changed = []
    change = threading.Thread(target=lambda: changed.append(succeeds("rx_rate", hz)))
    change.start()
    time.sleep(0.2)
    device.activateStream(rx)
    got = device.readStream(rx, [np.zeros(1000, np.complex64)], 1000, timeoutUs=1000000).ret
    change.join()
    device.closeStream(rx)
    return [changed[0], got > 0]

def close():
    global tx
    device.closeStream(tx)
    tx = None

steps = {"write": write, "burst_ack": burst_ack, "sleep": time.sleep, "activate": activate,
         "deactivate": lambda: device.deactivateStream(tx), "set_time": set_time,
         "step_time": step_time, "abort_write": abort_write, "set_rate": set_rate,
         "near": near, "write_in_step": write_in_step,
         "stream_error": stream_error, "succeeds": succeeds, "seconds_for": seconds_for,
         "rx_rate": rx_rate, "receive": receive,
         "activate_during_rx_rate": activate_during_rx_rate,
         "receive_during_rx_rate": receive_during_rx_rate,
         "other_client": other_client, "open": open_stream, "close": close}
open_stream()
results = [steps[name](*args) for name, *args in case["steps"]]
if tx is not None:
    device.closeStream(tx)
print("RESULTS " + json.dumps(results), flush=True)
'''


def run_case(env, daemon, steps, wire="cs12", chans=(0,), rates=()):
    """Runs the steps and returns their results with the daemon's report."""
    case = {"wire": wire, "chans": list(chans), "rates": list(rates), "steps": steps,
            "control": [TOOLS_DIR, daemon.addr, str(daemon.port)]}
    done = subprocess.run([sys.executable, "-u", "-c", CLIENT, daemon.device_args,
                           json.dumps(case)], env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, timeout=RUN_TIMEOUT_S)
    assert done.returncode == 0, done.stdout
    line = next(line for line in done.stdout.splitlines() if line.startswith("RESULTS "))
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        report = client.request("tx_report")
        ticks_per_sample = client.request("get_sample_rate")["tx_ticks_per_sample"]
    assert report["dir"] == "tx"
    return json.loads(line[len("RESULTS "):]), report, ticks_per_sample


def sent_elems(wire, elems):
    """Elements per channel on the wire, with the padding of the last block."""
    if wire != "bfp8":
        return elems
    return -(-elems // BFP8_BLOCK_SAMPLES) * BFP8_BLOCK_SAMPLES


def checksum(wire, elems, channels):
    """The daemon's checksum of the first samples the client writes, and of the
    padding of the last block."""
    total = 0
    for n in range(sent_elems(wire, elems * channels) // channels):
        for chan in range(channels):
            i, q = (n % 101 + 1, n % 97 - 120 * chan) if n < elems else (0, 0)
            total = (total * 31 + (i & 0xFFFF)) & 0xFFFFFFFF
            total = (total * 31 + (q & 0xFFFF)) & 0xFFFFFFFF
    return total


def data_packets(wire, elems, channels):
    per_packet = vita.samples_per_packet(wire, MTU) // channels
    return -(-elems // per_packet)


def assert_clean(report, tick_gaps=0):
    for counter in ("count_gaps", "late", "decode_errors", "bad_packet_class", "bad_stream_id"):
        assert report[counter] == 0, (counter, report)
    assert report["tick_gaps"] == tick_gaps, report
    # An end of burst must not be taken for the stream's hello.
    assert report["hello_packets"] == 1


@pytest.mark.parametrize("chans", [(0,), (0, 1)], ids=["one_channel", "two_channels"])
@pytest.mark.parametrize("wire", WIRES)
def test_an_empty_write_ends_the_burst(soapy_env, daemon, wire, chans):
    results, report, ticks_per_sample = run_case(
        soapy_env, daemon, [["write", BURST_ELEMS, False, 0], ["write", 0, True]],
        wire=wire, chans=chans)
    assert results == [BURST_ELEMS, 0]
    assert_clean(report)
    elems = sent_elems(wire, BURST_ELEMS)
    assert report["samples"] == elems * len(chans)
    assert report["packets"] == data_packets(wire, BURST_ELEMS, len(chans)) + 1
    assert report["bursts"] == 1
    assert report["end_of_burst_ticks"] == [report["first_ticks"] + elems * ticks_per_sample]


def test_the_end_tick_counts_timebase_ticks_not_samples(soapy_env, daemon):
    _, report, ticks_per_sample = run_case(
        soapy_env, daemon, [["write", BURST_ELEMS, False, 0], ["write", 0, True]],
        rates=[["rx", 2000000], ["tx", 1000000]])
    assert ticks_per_sample == 2
    assert_clean(report)
    assert report["end_of_burst_ticks"] == [report["first_ticks"] + BURST_ELEMS * 2]


@pytest.mark.parametrize("at_ms", [-50, 150], ids=["earlier", "later"])
def test_a_time_on_the_empty_write_does_not_move_the_end(soapy_env, daemon, at_ms):
    results, report, ticks_per_sample = run_case(
        soapy_env, daemon, [["write", BURST_ELEMS, False, 0], ["write", 0, True, at_ms]])
    assert results == [BURST_ELEMS, 0]
    assert_clean(report)
    assert report["end_of_burst_ticks"] == [
        report["first_ticks"] + BURST_ELEMS * ticks_per_sample]


def test_an_empty_write_without_an_open_burst_sends_nothing(soapy_env, daemon):
    # Before any burst, after a burst ended with samples, and after one ended
    # without them.
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 0, True],
        ["write", BURST_ELEMS, True, 0],
        ["write", 0, True],
        ["write", BURST_ELEMS, False, SECOND_BURST_MS],
        ["write", 0, True],
        ["write", 0, True],
    ])
    assert results == [0, BURST_ELEMS, 0, BURST_ELEMS, 0, 0]
    assert_clean(report)
    assert report["packets"] == 2 * data_packets("cs12", BURST_ELEMS, 1) + 1
    assert report["bursts"] == 2


def test_an_empty_write_without_end_of_burst_leaves_the_burst_open(soapy_env, daemon):
    _, report, _ = run_case(
        soapy_env, daemon, [["write", BURST_ELEMS, False, 0], ["write", 0, False]])
    assert report["packets"] == data_packets("cs12", BURST_ELEMS, 1)
    assert report["bursts"] == 0


@pytest.mark.parametrize("elems", [1, 1001])
@pytest.mark.parametrize("at_ms", [None, 150], ids=["untimed", "timed"])
def test_a_held_cs8_element_ends_the_burst_itself(soapy_env, daemon, at_ms, elems):
    # An odd cs8 element cannot go out on its own, so the module holds it. The
    # empty write flushes it, padded to a pair, with the end of burst.
    _, report, ticks_per_sample = run_case(
        soapy_env, daemon, [["write", elems, False, 0], ["write", 0, True, at_ms]], wire="cs8")
    assert_clean(report)
    assert report["samples"] == elems + 1
    assert report["bursts"] == 1
    assert report["end_of_burst_ticks"] == [
        report["first_ticks"] + (elems + 1) * ticks_per_sample]


def test_the_burst_is_acknowledged_and_the_stream_parks(soapy_env, daemon):
    starts_before = daemon.log().count("start_stream")
    results, report, ticks_per_sample = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0],
        ["write", 0, True],
        ["burst_ack"],
        ["deactivate"],
        ["activate"],
        ["write", BURST_ELEMS, False, SECOND_BURST_MS],
        ["write", 0, True],
        ["deactivate"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert ticks_per_sample == 1
    assert report["bursts"] == 2
    acked_ns = results[2]
    assert acked_ns is not None, "no burst ack arrived"
    assert abs(acked_ns - BURST_ELEMS * 500) <= 1000
    # The second burst resumed the parked stream instead of starting it again.
    assert daemon.log().count("start_stream") - starts_before == 1


@pytest.mark.parametrize("chans", [(0,), (0, 1)], ids=["one_channel", "two_channels"])
@pytest.mark.parametrize("wire", ["cs12", "bfp8"])
@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
@pytest.mark.parametrize("ending", ["with_samples", "empty", "deactivated"])
def test_a_burst_of_many_writes_has_no_zeros_in_it(soapy_env, daemon, wire, chans, timed, ending):
    # None of the writes is a whole number of bfp8 blocks, and some are shorter
    # than one.
    sizes = [1000, 3, 1, 501, 7, 700, 1000, 5]
    at_ms = [sum(sizes[:n]) / 1000 for n in range(len(sizes))]
    steps = [["write", size, False, at if timed or n == 0 else None]
             for n, (size, at) in enumerate(zip(sizes, at_ms))]
    if ending == "with_samples":
        steps[-1][2] = True
    else:
        steps.append(["write", 0, True] if ending == "empty" else ["deactivate"])
    results, report, _ = run_case(soapy_env, daemon, steps, wire=wire, chans=chans,
                                  rates=[["rx", 1000000], ["tx", 1000000]])
    assert results[:len(sizes)] == sizes
    assert_clean(report)
    assert report["samples"] == sent_elems(wire, sum(sizes) * len(chans))
    assert report["bursts"] == 1
    assert report["sample_checksum"] == checksum(wire, sum(sizes), len(chans))


@pytest.mark.parametrize("wire, block", [("cs8", 2), ("bfp8", 16)])
@pytest.mark.parametrize("gap", ["long", "short", "back"])
def test_held_elements_play_before_a_gap_in_the_burst(soapy_env, daemon, wire, block, gap):
    # 1001 elements leave some that cannot go out exactly on their own. They need
    # room for the zeros that pad them, up to the time of the next write.
    held = 1001 % block
    start = {"long": 1001 + block - held, "short": 1001 + block - held - 1, "back": 1000}[gap]
    kept = gap == "long" or start == 1001
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 1001, False, 0], ["write", 1600, True, start / 1000 + (50 if gap == "long" else 0)]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert results == [1001, 1600]
    for counter in ("count_gaps", "late", "decode_errors"):
        assert report[counter] == 0, report
    if start == 1001:
        # The next sample: the write belongs right behind the first one.
        assert report["samples"] == -(-2601 // block) * block
    else:
        assert report["samples"] == 1001 - held + (block if kept else 0) + 1600


# The elements of a write of 1001 that wait for the next one.
HELD = [("cs8", 2, 1), ("bfp8", 16, 9)]


@pytest.mark.parametrize("wire, block, held", HELD)
def test_held_elements_are_not_sent_once_their_time_has_passed(soapy_env, daemon, wire, block,
                                                                held):
    # The board would count them as late, which the program did not cause.
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 1001, False, 0], ["sleep", 0.4], ["write", 1600, True, 1000]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert results[2] == 1600
    assert_clean(report, tick_gaps=1)
    assert report["samples"] == 1001 - held + 1600


@pytest.mark.parametrize("wire, block, held", HELD)
def test_an_activation_time_is_not_for_held_elements(soapy_env, daemon, wire, block, held):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 1001, False, 0], ["activate", 300], ["write", 1600, True], ["burst_ack"]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert_clean(report, tick_gaps=1)
    assert report["samples"] == 1001 - held + block + 1600
    assert results[3] is not None, "no burst ack arrived"
    assert abs(results[3] - (300 + 1.6) * 1000000) <= 1000


@pytest.mark.parametrize("ending", [["deactivate"], ["write", 1600, True, 300],
                                    ["activate", 300]],
                         ids=["deactivated", "timed_write", "activated"])
@pytest.mark.parametrize("wire, block, held", HELD)
def test_a_burst_of_only_held_elements_plays(soapy_env, daemon, wire, block, held, ending):
    # Its time is only worked out when it is sent, so it cannot have passed.
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", held, False], ["sleep", 0.05], ending],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert_clean(report, tick_gaps=1 if ending[0] == "write" else 0)
    assert report["samples"] == block + (1600 if ending[0] == "write" else 0)


@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
@pytest.mark.parametrize("rest_s", [0, 0.4], ids=["ahead", "played"])
@pytest.mark.parametrize("wire, block, held", HELD)
def test_held_elements_from_before_a_step_back_do_not_hold_up_the_next_burst(
        soapy_env, daemon, wire, block, held, rest_s, timed):
    # Their time is on the old clock, whether it has passed there or not.
    at = [100] if timed else []
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", 1001, False, 0],
        ["sleep", rest_s],
        ["set_time", 40],
        ["deactivate"],
        ["activate"],
        ["write", 1600, True, *at],
        ["burst_ack", 10],
    ], wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert report["samples"] == 1001 - held + 1600
    assert results[7] is not None, "no burst ack arrived"
    if timed:
        assert abs(results[7] - 101.6 * 1000000) <= 1000
    else:
        assert -200 * 1000000 < results[7] < 1000 * 1000000


@pytest.mark.parametrize("wire, block, held", HELD)
def test_held_elements_from_before_a_step_back_do_not_play_before_a_timed_write(
        soapy_env, daemon, wire, block, held):
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", 1001, False, 0],
        ["sleep", 0.4],
        ["set_time", 40],
        ["write", 1600, True, 300],
        ["burst_ack", 10],
    ], wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert report["samples"] == 1001 - held + 1600
    assert results[5] is not None, "no burst ack arrived"
    assert abs(results[5] - 301.6 * 1000000) <= 1000


@pytest.mark.parametrize("rest", [[["activate", 900]], [["deactivate"], ["activate"]]],
                         ids=["activated", "deactivated"])
@pytest.mark.parametrize("wire, block, held", HELD)
def test_held_elements_that_played_before_a_small_step_back_do_not_play_again(
        soapy_env, daemon, wire, block, held, rest):
    # On the new clock their time has not come yet.
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", 1001, False, 0], ["sleep", 0.4], ["step_time", -300],
        *rest, ["write", 1600, True]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert report["samples"] == 1001 - held + 1600


@pytest.mark.parametrize("change", [(40, 100), (100, 40)], ids=["forward", "back"])
@pytest.mark.parametrize("wire, block, held", HELD)
def test_a_burst_of_only_held_elements_goes_on_by_the_new_clock(soapy_env, daemon, wire, block,
                                                                held, change):
    # By the old time, all of the burst would be late, or a minute ahead.
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", change[0]], ["write", held, False, 0], ["set_time", change[1]],
        ["write", 1000, True], ["burst_ack", 10]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert_clean(report)
    assert report["samples"] >= 1000 + held
    assert results[4] is not None, "no burst ack arrived"


@pytest.mark.parametrize("wire, block, held", HELD)
def test_held_elements_without_a_time_play_after_a_step_back(soapy_env, daemon, wire, block,
                                                             held):
    _, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100], ["write", held, False], ["set_time", 40], ["activate", 300],
        ["write", 1600, True]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert_clean(report, tick_gaps=1)
    assert report["samples"] == block + 1600


@pytest.mark.parametrize("wire, block, held", HELD)
def test_activating_an_open_burst_keeps_held_elements(soapy_env, daemon, wire, block, held):
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", 1001, False, 0], ["activate"], ["write", 1600, True, 1000]],
        wire=wire, rates=[["rx", 1000000], ["tx", 1000000]])
    assert_clean(report, tick_gaps=1)
    assert report["samples"] == 1001 - held + block + 1600


@pytest.mark.parametrize("bursts_after", [0, 1])
def test_an_empty_write_does_not_restart_a_starved_stream(soapy_env, daemon, bursts_after):
    starts_before = daemon.log().count("start_stream")
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0],
        ["sleep", STARVE_S],
        ["write", 0, True],
        ["write", 0, True],
        ["write", 0, False],
    ] + bursts_after * [["write", BURST_ELEMS, True]])
    assert (results[0], *results[2:]) == (BURST_ELEMS, 0, 0, 0, *bursts_after * [BURST_ELEMS])
    # Stopping the starved stream already ended its burst. The empty writes
    # send nothing, and only the next samples restart the stream.
    assert daemon.log().count("start_stream") - starts_before == 1 + bursts_after
    assert report["packets"] == (1 + bursts_after) * data_packets("cs12", BURST_ELEMS, 1)
    assert report["bursts"] == bursts_after


# The odd cs8 burst leaves an element held, which belongs to the lost burst too.
@pytest.mark.parametrize("wire, elems", [("cs12", BURST_ELEMS), ("cs8", BURST_ELEMS + 1)])
def test_reactivating_a_starved_stream_forgets_its_burst(soapy_env, daemon, wire, elems):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", elems, False, 0],
        ["sleep", STARVE_S],
        ["activate"],
        ["write", 0, True],
        ["write", 1000, True],
    ], wire=wire)
    assert (results[0], *results[3:]) == (elems, 0, 1000)
    assert report["samples"] == BURST_ELEMS + 1000
    assert report["packets"] == (data_packets(wire, BURST_ELEMS, 1)
                                 + data_packets(wire, 1000, 1))
    assert report["bursts"] == 1


def test_deactivating_ends_a_burst_with_samples_queued(soapy_env, daemon):
    starts_before = daemon.log().count("start_stream")
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0],
        ["deactivate"],
        ["burst_ack"],
        ["activate"],
        ["write", BURST_ELEMS, False, 300],
        ["deactivate"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["bursts"] == 2
    assert report["packets"] == 2 * (data_packets("cs12", BURST_ELEMS, 1) + 1)
    assert report["end_of_burst_ticks"][0] == report["first_ticks"] + BURST_ELEMS
    assert results[2] is not None, "no burst ack arrived"
    assert abs(results[2] - BURST_ELEMS * 500) <= 1000
    # The second burst resumed the parked stream instead of starting it again.
    assert daemon.log().count("start_stream") - starts_before == 1


@pytest.mark.parametrize("idle_s", [0.6, STARVE_S], ids=["played", "starved"])
def test_deactivating_after_the_burst_played_sends_nothing(soapy_env, daemon, idle_s):
    # Stopping the stream ends a burst with nothing left to play. An end of
    # burst sent then would only count as late.
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0], ["sleep", idle_s], ["deactivate"]])
    assert report["packets"] == data_packets("cs12", BURST_ELEMS, 1)
    assert report["bursts"] == 0
    assert report["late"] == 0


# How the first burst ends, and by how many samples the next one must miss its
# end: an empty end-of-burst packet takes the sample period it is stamped with.
BURST_ENDINGS = {
    "with_its_samples": ([["write", BURST_ELEMS, True, 0]], 0),
    "with_an_empty_write": ([["write", BURST_ELEMS, False, 0], ["write", 0, True]], 1),
    "by_deactivating": ([["write", BURST_ELEMS, False, 0], ["deactivate"], ["activate"]], 1),
}


@pytest.mark.parametrize("ending", BURST_ENDINGS)
def test_an_untimed_burst_waits_for_the_one_still_queued(soapy_env, daemon, ending):
    # The first burst starts 200 ms ahead, so the 10 ms lead of an untimed write
    # would put the second one in front of it, where the board drops it.
    first, gap = BURST_ENDINGS[ending]
    _, report, ticks_per_sample = run_case(
        soapy_env, daemon, first + [["write", BURST_ELEMS, True], ["burst_ack"], ["burst_ack"]],
        rates=[["rx", 2000000], ["tx", 1000000]])
    assert_clean(report)
    assert report["unplayed"] == 0
    first_end = report["first_ticks"] + BURST_ELEMS * ticks_per_sample
    assert report["end_of_burst_ticks"] == [
        first_end, first_end + (gap + BURST_ELEMS) * ticks_per_sample]


def test_activating_during_a_burst_continues_behind_its_queue(soapy_env, daemon):
    _, report, ticks_per_sample = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0], ["activate"], ["write", BURST_ELEMS, True]])
    assert_clean(report)
    assert report["end_of_burst_ticks"] == [
        report["first_ticks"] + 2 * BURST_ELEMS * ticks_per_sample]


def test_a_deactivated_stream_plays_a_burst_queued_far_ahead(soapy_env, daemon):
    stops_before = daemon.log().count("stop_stream")
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 1600],
        ["deactivate"],
        ["burst_ack"],
        ["sleep", 0.5],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["unplayed"] == 0
    assert results[2] is not None, "no burst ack arrived"
    assert abs(results[2] - (1600 * 1000000 + BURST_ELEMS * 500)) <= 1000
    assert daemon.log().count("stop_stream") - stops_before == 1


@pytest.mark.parametrize("end", [["deactivate"], ["write", 100, False, 950]],
                         ids=["parked", "burst_open"])
def test_closing_does_not_wait_for_queued_bursts(soapy_env, daemon, end):
    # The parked case closes after the half second a deactivated stream always
    # stays started, while it waits for its burst to play.
    results, report, _ = run_case(soapy_env, daemon, [
        # Near enough that stopping the stream would wait for it.
        ["write", BURST_ELEMS, True, 900 if end[0] == "deactivate" else 500],
        end,
        ["sleep", 0.6 if end[0] == "deactivate" else 0],
        ["seconds_for", "close"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[-1] < 0.3
    assert report["unplayed"] >= data_packets("cs12", BURST_ELEMS, 1)


@pytest.mark.parametrize("end", [False, True], ids=["plain", "end_of_burst"])
def test_an_empty_write_keeps_the_activation_time(soapy_env, daemon, end):
    results, report, _ = run_case(soapy_env, daemon, [
        ["deactivate"],
        ["activate", SECOND_BURST_MS],
        ["write", 0, end],
        ["write", BURST_ELEMS, True],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert results[4] is not None, "no burst ack arrived"
    assert abs(results[4] - (SECOND_BURST_MS * 1000000 + BURST_ELEMS * 500)) <= 1000


def test_a_held_first_cs8_element_keeps_its_time(soapy_env, daemon):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 1, False, SECOND_BURST_MS],
        ["write", 999, True],
        ["burst_ack"],
    ], wire="cs8", rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["samples"] == 1000
    assert results[2] is not None, "no burst ack arrived"
    assert abs(results[2] - (SECOND_BURST_MS * 1000000 + 1000 * 500)) <= 1000


def test_a_held_first_cs8_element_does_not_outlive_deactivation(soapy_env, daemon):
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", 1, False], ["deactivate"], ["activate", SECOND_BURST_MS],
        ["write", 1000, True]], wire="cs8")
    # The element plays on its own, padded to a pair, and not in the next burst.
    assert_clean(report)
    assert report["samples"] == 1002
    assert report["bursts"] == 2


def test_a_held_first_cs8_element_does_not_fix_the_time_of_an_untimed_burst(soapy_env, daemon):
    _, report, _ = run_case(soapy_env, daemon, [
        ["write", 1, False], ["sleep", 0.05], ["write", 999, True]], wire="cs8")
    assert_clean(report)
    assert report["samples"] == 1000


@pytest.mark.parametrize("seconds", [40, 200], ids=["back", "forward"])
def test_setting_the_clock_drops_a_burst_queued_by_the_old_one(soapy_env, daemon, seconds):
    # If the clock goes back by a minute, the queued burst would hold up
    # everything after it for that long. If it goes forward, the board drops it.
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 2000],
        ["deactivate"],
        ["set_time", seconds],
        ["activate"],
        ["write", BURST_ELEMS, True],
        # The end of the dropped burst can be reported too, with its old time.
        ["burst_ack", 10],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["bursts"] == 2
    assert report["unplayed"] + report["late"] >= data_packets("cs12", BURST_ELEMS, 1)
    # Untimed, so it starts soon after the clock was set.
    assert results[6] is not None, "no burst ack arrived"
    assert -200 * 1000000 < results[6] < 3000 * 1000000


def test_setting_the_clock_back_starts_the_next_burst_by_the_new_one(soapy_env, daemon):
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["set_time", 40],
        ["write", BURST_ELEMS, True],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[2] is not None, "no burst ack arrived"
    assert 40 < report["end_of_burst_ticks"][1] / 2000000 < 41


# The fake daemon delivers a status report from before each change 5 ms after it:
# with the next burst already queued, or before.
@pytest.mark.parametrize("settle_s", [0, 0.05], ids=["at_once", "settled"])
@pytest.mark.parametrize("change", [["set_time", 40], ["set_time", 99.5], ["set_time", 200],
                                    ["set_rate", 1000000], ["set_rate", 4000000]],
                         ids=["far_back", "just_back", "forward", "slower", "faster"])
def test_a_change_of_the_clock_leaves_nothing_of_the_old_time(soapy_env, daemon, change, settle_s):
    # Taking a time from before the change for the current one can make a queued
    # burst look played, so that it is acknowledged or cut off early.
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["deactivate"],
        change,
        ["sleep", settle_s],
        ["activate"],
        ["write", BURST_ELEMS, False, 100],
        ["deactivate"],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["late"] == 0
    assert report["unplayed"] == 0
    assert report["bursts"] == 2
    assert results[9] is not None, "no burst ack arrived"


@pytest.mark.parametrize("wait", [["burst_ack"], ["set_rate", 1000000]], ids=["ack", "rate_change"])
def test_a_queued_burst_plays_before_the_stream_ends(soapy_env, daemon, wait):
    # The board reports a packet as consumed when it reads it into its sample
    # buffer, which holds this whole burst long before its time.
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, True, SECOND_BURST_MS], ["deactivate"], wait, ["close"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["unplayed"] == 0


def test_a_burst_in_front_of_the_queue_does_not_shorten_it(soapy_env, daemon):
    # The board plays its queue in order, so it drops the second burst. The third
    # goes behind the first, and the stream runs until both have played.
    _, report, ticks_per_sample = run_case(soapy_env, daemon, [
        ["write", 4000, True, 1600],
        ["write", 1000, True, 100],
        ["write", 1000, True],
        ["deactivate"],
        ["sleep", 2.2],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["late"] == data_packets("cs12", 1000, 1)
    assert report["unplayed"] == 0
    first_end = report["first_ticks"] + 4000 * ticks_per_sample
    assert report["end_of_burst_ticks"][2] == first_end + 1000 * ticks_per_sample


@pytest.mark.parametrize("rest", [[["write", 4000, True, 0], ["write", 1000, True]],
                                  [["write", 4000, False, 0], ["deactivate"]]],
                         ids=["next_burst", "deactivated"])
def test_a_small_step_of_the_clock_keeps_the_queue(soapy_env, daemon, rest):
    _, report, _ = run_case(soapy_env, daemon, [
        rest[0], ["step_time", 1], rest[1], ["sleep", 0.4]],
        rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["late"] == 0
    assert report["unplayed"] == 0


def test_the_window_limits_a_stream_whose_clock_went_back(soapy_env, daemon_with):
    # What the board last reported as consumed is then beyond everything sent.
    window = 32
    results, report, _ = run_case(soapy_env, daemon_with("--window", str(window)), [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["set_time", 40],
        ["sleep", 0.05],
        ["write", 4 * BURST_ELEMS, False, 5000],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[2] is not None, "no burst ack arrived"
    assert data_packets("cs12", results[5], 1) == window


@pytest.mark.parametrize("chans", [(0,), (0, 1)], ids=["one_channel", "two_channels"])
def test_the_window_counts_what_waits_for_the_sample_buffer(soapy_env, daemon_with, chans):
    window = 32
    results, _, _ = run_case(soapy_env, daemon_with("--window", str(window)), [
        ["write", 10 * BURST_ELEMS, False, 5000]], chans=chans)
    assert data_packets("cs12", results[0], len(chans)) == BUFFERED_PACKETS + window


def test_deactivating_ends_a_write_held_up_by_the_window(soapy_env, daemon_with):
    results, _, _ = run_case(soapy_env, daemon_with("--window", "32"), [
        ["abort_write", 4 * BURST_ELEMS, 5000]])
    assert results[0] < 0.4


@pytest.mark.parametrize("failure", [["--stop-timeout-once"], ["--lose-reply", "stop_stream"]],
                         ids=["still_stopping", "stopped"])
def test_a_failed_stop_is_repeated_before_the_next_start(soapy_env, daemon_with, failure):
    # Setting the clock stops the deactivated stream. The time is set even if
    # that fails, and the next activation makes up for it.
    results, report, _ = run_case(soapy_env, daemon_with(*failure), [
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["deactivate"],
        ["set_time", 100],
        ["activate"],
        ["write", BURST_ELEMS, True, SECOND_BURST_MS],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["unplayed"] == 0
    assert results[6] is not None, "no burst ack arrived"
    assert 100 < report["end_of_burst_ticks"][1] / 2000000 < 101


def test_deactivating_while_a_starved_stream_stops(soapy_env, daemon_with):
    # The stream stops half a second after it was found starved, which takes a
    # second without writes. The daemon refuses to stop a stopped stream.
    daemon = daemon_with("--delay", "stop_stream:600")
    results, _, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 0], ["sleep", 1.8], ["deactivate"]])
    assert results[2] in (None, 0)
    assert daemon.log().count("stop_stream") == 1
    assert "is not running" not in daemon.log()


def test_activation_survives_a_failed_clock_read(soapy_env, daemon_with):
    _, report, _ = run_case(soapy_env, daemon_with("--refuse", "get_hardware_time"), [
        ["write", BURST_ELEMS, True, 0], ["burst_ack"]], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["unplayed"] == 0


def test_a_rate_set_by_another_client_restarts_the_clock_estimate(soapy_env, daemon_with):
    # The estimate counts in ticks, so one from the old rate is far off. The
    # other client takes over the radio, which closes this one's stream.
    window = 32
    results, _, _ = run_case(soapy_env, daemon_with("--window", str(window)), [
        ["deactivate"],
        ["sleep", 1],
        ["other_client", "set_sample_rate", {"hz": 4000000}],
        ["succeeds", "activate"],
        ["close"],
        ["open"],
        ["sleep", 0.05],
        ["write", 10 * BURST_ELEMS, False, 5000],
    ], rates=[["rx", 1000000], ["tx", 1000000]])
    assert results[3] is False
    # The board takes in what its sample buffer holds, and the window counts what
    # waits behind that.
    assert data_packets("cs12", results[7], 1) == BUFFERED_PACKETS + window


def test_receive_starts_at_the_same_rate_while_transmit_runs(soapy_env, daemon):
    # Far enough ahead that starting receive does not make the rest late.
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", 3 * BURST_ELEMS, False, 1000],
        ["receive", 2000000],
        ["write", BURST_ELEMS, True],
        ["burst_ack"],
        ["succeeds", "rx_rate", 1000000],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert results[1] is True, "no samples arrived"
    assert results[3] is not None, "no burst ack arrived"
    assert report["unplayed"] == 0
    # The stream is still active, so another rate is refused.
    assert results[4] is False


@pytest.mark.parametrize("steps", [
    [["rx_rate", 2000000], ["deactivate"]],
    [["deactivate"], ["rx_rate", 2000000]],
], ids=["active", "deactivated"])
def test_setting_the_rate_in_force_keeps_a_burst_queued_far_ahead(soapy_env, daemon, steps):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 2500],
        *steps,
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert report["unplayed"] == 0
    assert results[3] is not None, "no burst ack arrived"
    assert abs(results[3] - (2500 * 1000000 + BURST_ELEMS * 500)) <= 1000


def test_the_rate_in_force_may_have_settled_below_the_request(soapy_env, daemon_with):
    rate = 2083340
    results, report, _ = run_case(soapy_env, daemon_with("--settle-low", "1"), [
        ["write", BURST_ELEMS, False, 2500],
        ["deactivate"],
        ["rx_rate", rate],
        ["burst_ack"],
    ], rates=[["rx", rate], ["tx", rate]])
    assert_clean(report)
    assert report["unplayed"] == 0
    assert results[3] is not None, "no burst ack arrived"


@pytest.mark.parametrize("failing, returns", [
    (["receive", 2000000, 4000000], True),
    (["succeeds", "rx_rate", 100000000], False),
], ids=["receive_runs", "out_of_range"])
def test_a_failed_rate_change_keeps_what_a_deactivated_stream_has_queued(soapy_env, daemon,
                                                                         failing, returns):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, False, 2500],
        ["deactivate"],
        failing,
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert results[2] is returns
    assert report["unplayed"] == 0
    assert results[3] is not None, "no burst ack arrived"


def test_receive_that_starts_during_a_rate_change_does_not_make_it_fail(soapy_env, daemon):
    # The change gives up what the deactivated stream has queued, and would have
    # done so for nothing if receive came in between.
    results, _, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, True, 500],
        ["write", BURST_ELEMS, True, 3000],
        ["deactivate"],
        ["receive_during_rx_rate", 4000000],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[3] == [True, True]


def test_a_lost_answer_to_stopping_receive_does_not_block_a_rate_change(soapy_env, daemon_with):
    results, _, _ = run_case(soapy_env, daemon_with("--lose-reply", "stop_stream:1"), [
        ["write", BURST_ELEMS, False, 2500],
        ["deactivate"],
        ["receive", 2000000],
        ["succeeds", "rx_rate", 4000000],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[2] is False, "stopping receive did not fail"
    assert results[3] is True


def test_a_rate_change_while_the_stream_starts_restarts_the_clock_estimate(soapy_env, daemon_with):
    # The board counts twice as fast after the change. By the estimate from
    # before it, every packet would have played, and nothing held up the writes.
    results, _, _ = run_case(soapy_env, daemon_with("--delay", "set_sample_rate:300"), [
        ["close"],
        ["open"],
        ["deactivate"],
        ["sleep", 1],
        ["activate_during_rx_rate", 2000000],
        ["seconds_for", "write", 500000],
    ], rates=[["rx", 1000000], ["tx", 1000000]])
    # Half a second of samples, less what the window and the buffer hold.
    assert results[5] > 0.15


def test_a_clock_set_by_another_client_restarts_the_clock_estimate(soapy_env, daemon):
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["close"],
        ["other_client", "set_hardware_time", {"ticks": 40 * 2000000}],
        ["open"],
        ["write", BURST_ELEMS, False, 0],
        ["deactivate"],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert_clean(report)
    assert results[6] is not None, "no burst ack arrived"
    assert report["unplayed"] == 0


def test_an_active_stream_goes_on_after_the_clock_went_back(soapy_env, daemon_with):
    # The packets that played before keep the old time, and must not take up the
    # window until it comes round again.
    results, _, _ = run_case(soapy_env, daemon_with("--window", "32"), [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["set_time", 40],
        ["write_in_step", 0.5],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[4] == 0


@pytest.mark.parametrize("left_ms, options", [(0, []), (48, ["--delay", "set_hardware_time:50"])],
                         ids=["before_the_request", "during_the_request"])
def test_a_burst_that_just_played_is_reported_when_the_clock_goes_back(soapy_env, daemon_with,
                                                                       left_ms, options):
    # By the new clock its end is still ahead, and the next burst's report waits
    # behind it.
    results, _, _ = run_case(soapy_env, daemon_with(*options), [
        ["set_time", 100],
        ["write", 1000, True, 0],
        ["near", 1, left_ms, "step_time", -60000],
        ["write", 1000, True, 100],
        ["burst_ack"],
        ["burst_ack"],
    ], rates=[["rx", 1000000], ["tx", 1000000]])
    assert results[4] is not None and results[5] is not None


def test_a_step_back_near_the_end_of_the_queue_keeps_it(soapy_env, daemon):
    # Taken for played, the queue would get the next burst put in front of it. On a
    # loaded host the step can come after its end, and then says nothing.
    for _ in range(10):
        results, report, _ = run_case(soapy_env, daemon, [
            ["set_time", 100],
            ["write", 4000, True, 0],
            ["near", 2, 6, "step_time", -500],
            ["write", 1000, True],
            ["sleep", 0.6],
        ], rates=[["rx", 2000000], ["tx", 2000000]])
        if results[2] < 4:
            break
    else:
        pytest.skip("the host is too slow")
    assert report["late"] == 0


def test_an_open_burst_goes_on_by_the_new_clock(soapy_env, daemon):
    # Ending it by the old clock would hold up what follows for a minute.
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", 1000, False, 0],
        ["sleep", 0.4],
        ["set_time", 40],
        ["write", 0, True],
        ["write", 1000, True, 200],
        ["burst_ack", 10],
        ["burst_ack", 10],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert 40 < report["end_of_burst_ticks"][0] / 2000000 < 41
    assert results[7] is not None, "no burst ack arrived"
    assert report["unplayed"] == 0


def test_a_transmission_without_times_goes_on_after_the_clock_went_forward(soapy_env, daemon):
    # Samples of it are still queued, as they always are. Those the new time has
    # passed are late, but what is written from then on must play.
    results, report, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", 1000, False, 0],
        ["set_time", 200],
        ["write", BURST_ELEMS, True],
        ["burst_ack", 10],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["late"] == data_packets("cs12", 1000, 1)
    assert 200 < report["end_of_burst_ticks"][0] / 2000000 < 201
    assert results[4] is not None, "no burst ack arrived"


@pytest.mark.parametrize("wire, rest", [
    ("cs12", [["activate", 300], ["write", 1000, True]]),
    ("cs8", [["write", 1, False, 300], ["write", 999, True]]),
], ids=["activation", "held_element"])
def test_a_time_given_after_the_clock_went_back_holds(soapy_env, daemon, wire, rest):
    # The open burst needs a new time then, but not once it has been given one.
    results, _, _ = run_case(soapy_env, daemon, [
        ["set_time", 100],
        ["write", 1000, False, 0],
        ["sleep", 0.4],
        ["set_time", 40],
        *rest,
        ["burst_ack", 10],
    ], wire=wire, rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[6] is not None, "no burst ack arrived"
    assert abs(results[6] - 300500000) <= 1000


@pytest.mark.parametrize("chans", [(0,), (0, 1)], ids=["one_channel", "two_channels"])
def test_the_window_holds_past_the_count_from_before_the_clock_went_back(soapy_env, daemon_with,
                                                                         chans):
    # The burst passes the tick up to which the board has counted packets as
    # consumed, 200 packets in. The count still says nothing about those 200.
    window = 256
    ahead = 200 * vita.samples_per_packet("cs12", MTU) // len(chans)
    results, _, _ = run_case(soapy_env, daemon_with("--window", str(window)), [
        ["set_time", 100],
        ["write", BURST_ELEMS, True, 0],
        ["burst_ack"],
        ["set_time", 98],
        ["write", 5 * ahead, False, 2000 + (BURST_ELEMS - ahead) / 2000],
    ], chans=chans, rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[2] is not None, "no burst ack arrived"
    assert data_packets("cs12", results[4], len(chans)) <= BUFFERED_PACKETS + window


def test_a_second_change_of_the_clock_still_ignores_an_old_status_report(soapy_env, daemon_with):
    # The report from before the first change arrives during the second one, and
    # by the old clock the second burst would have played.
    results, _, _ = run_case(soapy_env, daemon_with("--delay", "set_hardware_time:20"), [
        ["set_time", 50],
        ["write", 1000, True, 0],
        ["burst_ack"],
        ["set_time", 0],
        ["write", 1000, True, 500],
        ["step_time", 1],
        ["seconds_for", "burst_ack", 10],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[6] > 0.3


def test_setting_the_rate_in_force_still_ignores_an_old_status_report(soapy_env, daemon):
    # The report from before the clock went back arrives after the rate was set
    # again, and by the old clock the second burst would have played.
    results, _, _ = run_case(soapy_env, daemon, [
        ["set_time", 50],
        ["write", 1000, True, 0],
        ["burst_ack"],
        ["set_time", 0],
        ["rx_rate", 2000000],
        ["write", 1000, True, 500],
        ["seconds_for", "burst_ack", 10],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[6] > 0.3


def test_a_burst_that_ends_at_the_limit_of_the_wait_is_reported(soapy_env, daemon):
    # Changing the rate waits up to 1 s for the burst to play. The status report
    # that says so follows up to 10 ms later.
    cycles = 3
    results, report, _ = run_case(soapy_env, daemon, cycles * [
        ["activate"],
        ["set_time", 0],
        ["write", 1000, True, 1000],
        ["deactivate"],
        ["near", 1000.5, 997, "set_rate", 2000000],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert report["unplayed"] == 0
    assert None not in results[5::6]


def test_a_stream_error_survives_a_change_of_the_clock(soapy_env, daemon_with):
    # The daemon reports it once. The rest of that status report is out of date.
    results, _, _ = run_case(soapy_env, daemon_with("--error-at-clock-change"), [
        ["sleep", 0.1], ["set_time", 0], ["stream_error"]])
    assert results[2] is True


def test_a_refused_untimed_write_does_not_fix_the_time_of_the_next(soapy_env, daemon_with):
    window = 32
    queued = (BUFFERED_PACKETS + window) * vita.samples_per_packet("cs12", MTU)
    results, report, _ = run_case(soapy_env, daemon_with("--window", str(window)), [
        ["write", queued, True, 1800],
        ["write", 1000, True],
        ["sleep", 1.5],
        ["write", 1000, True],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results == [queued, -1, None, 1000]
    assert_clean(report)


def test_a_discarded_burst_is_not_reported_as_played(soapy_env, daemon):
    results, report, _ = run_case(soapy_env, daemon, [
        ["write", BURST_ELEMS, True, 2500],
        ["deactivate"],
        # The board reads it into its sample buffer meanwhile.
        ["sleep", 0.1],
        ["seconds_for", "set_rate", 4000000],
        ["burst_ack"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    # There is no point in waiting for a burst that cannot play within the wait.
    assert results[3] < 0.5
    assert report["unplayed"] == data_packets("cs12", BURST_ELEMS, 1)
    assert results[4] is None


def test_aborting_does_not_wait_for_a_burst_far_ahead(soapy_env, daemon_with):
    # The second burst fills the window, so its end cannot be sent.
    results, _, _ = run_case(soapy_env, daemon_with("--window", "32"), [
        ["write", 1000, True, 3000],
        ["abort_write", 10 * BURST_ELEMS, 3100],
        ["activate"],
        ["write", 1000, True, 3000],
        ["write", 10 * BURST_ELEMS, False, 3100],
        ["seconds_for", "deactivate"],
    ], rates=[["rx", 2000000], ["tx", 2000000]])
    assert results[1] < 0.4
    assert results[5] < 0.6


def test_a_starved_stream_tries_again_after_a_failed_restart(soapy_env, daemon_with):
    results, report, _ = run_case(soapy_env, daemon_with("--refuse", "start_stream:2"), [
        ["write", 1000, False, 0],
        ["sleep", 1.9],
        ["succeeds", "write", 1000, True],
        ["succeeds", "write", 1000, True],
        ["burst_ack"],
    ])
    assert results[2:4] == [False, True]
    assert results[4] is not None, "no burst ack arrived"
    assert report["unplayed"] == 0
