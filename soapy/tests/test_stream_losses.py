"""What a program sees of samples the board lost, of samples from before a stream
started again, of a stream that stopped on its own, and of its own time-outs.

Runs the module through the SoapySDR Python bindings against
tools/fake_daemon.py, like test_session_recovery.py.
"""

import contextlib
import subprocess
import sys
import time

import pytest

from test_session_recovery import FakeDaemon, free_port

RATE_HZ = 4915200
ELEMS = 481
RUN_TIMEOUT_S = 10.0

soapy = pytest.importorskip("SoapySDR")
np = pytest.importorskip("numpy")


@contextlib.contextmanager
def opened(tmp_path, direction, *daemon_args, stream_args=None, clock_s=None,
           device_args=""):
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"), *daemon_args)
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}{device_args}")
        stream = device.setupStream(direction, soapy.SOAPY_SDR_CF32, [0], stream_args or {})
        if clock_s is not None:
            device.setHardwareTime(clock_s * 1000000000)
        device.activateStream(stream)
        yield device, stream
        device.closeStream(stream)
        del device
    finally:
        daemon.stop()


def ticks(result):
    return round(result.timeNs * RATE_HZ / 1e9)


def read(device, stream):
    chunk = np.zeros(ELEMS, dtype=np.complex64)
    return device.readStream(stream, [chunk], ELEMS, timeoutUs=1000000)


def read_packets(device, stream, count):
    """The first tick of each packet, or the error between two of them."""
    seen = []
    deadline = time.monotonic() + RUN_TIMEOUT_S
    while sum(1 for kind, _ in seen if kind == "data") < count:
        assert time.monotonic() < deadline, seen[-5:]
        result = read(device, stream)
        if result.ret == ELEMS:
            seen.append(("data", ticks(result)))
        else:
            seen.append(("error", result.ret))
    return seen


def holes(seen):
    """How many packets are missing at each jump, and whether an overflow was
    reported exactly there and nowhere else."""
    found = []
    last = None
    overflows = 0
    for kind, value in seen:
        if kind == "error":
            assert value == soapy.SOAPY_SDR_OVERFLOW
            overflows += 1
            continue
        missing = 0 if last is None else (value - last) / ELEMS - 1
        assert overflows == (1 if missing else 0), (overflows, missing)
        if missing:
            found.append(missing)
        last, overflows = value, 0
    return found


# The packet count has four bits, so 16 lost packets leave no trace in it. The
# board loses samples without a trace in it anyway.
@pytest.mark.parametrize("packets", [1, 16, 40])
def test_lost_samples_are_reported_where_they_are_missing(tmp_path, packets):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-hole", "30:%d" % packets) as (device, rx):
        # The packets on both sides of the hole are queued when the first is read.
        time.sleep(0.05)
        assert holes(read_packets(device, rx, 60)) == [packets]


@pytest.mark.parametrize("queue", [{"stream_args": {"rx_queue": "8"}},
                                   {"device_args": ",rx_queue=8"}], ids=["stream", "device"])
def test_a_slow_reader_gets_the_overflow_behind_what_was_queued(tmp_path, queue):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, **queue) as (device, rx):
        time.sleep(0.2)
        seen = read_packets(device, rx, 30)
        assert [kind for kind, _ in seen[:9]] == ["data"] * 8 + ["error"]
        assert holes(seen)[0] > 16


def test_a_partly_read_packet_after_a_loss_reports_it_once(tmp_path):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-hole", "1:3") as (device, rx):
        assert read(device, rx).ret == ELEMS
        chunk = np.zeros(100, dtype=np.complex64)
        got = [device.readStream(rx, [chunk], 100, timeoutUs=1000000).ret for _ in range(6)]
        assert got == [soapy.SOAPY_SDR_OVERFLOW, 100, 100, 100, 100, 81]


@pytest.mark.parametrize("seconds", [0, 200], ids=["back", "forward"])
def test_setting_the_clock_is_not_a_loss(tmp_path, seconds):
    # The samples lost shortly after it still are.
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-hole", "300:5") as (device, rx):
        assert read(device, rx).ret == ELEMS
        device.setHardwareTime(100 * 1000000000)
        read_packets(device, rx, 30)
        device.setHardwareTime(seconds * 1000000000)
        seen = read_packets(device, rx, 400)
        errors = [n for n, (kind, _) in enumerate(seen) if kind == "error"]
        assert len(errors) == 1
        before, after = seen[errors[0] - 1][1], seen[errors[0] + 1][1]
        assert (after - before) / ELEMS - 1 == 5
        assert abs(after / RATE_HZ - seconds) < 5


def test_two_clock_changes_in_a_row_are_not_a_loss(tmp_path):
    # The step of the first one can still be on its way when the second begins.
    with opened(tmp_path, soapy.SOAPY_SDR_RX) as (device, rx):
        for _ in range(10):
            for seconds in (100, 50):
                device.setHardwareTime(seconds * 1000000000)
            seen = read_packets(device, rx, 400)
            assert [kind for kind, _ in seen if kind == "error"] == []


def test_a_stream_that_stopped_just_after_the_clock_went_back_says_so(tmp_path):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--fail-after", "500", clock_s=100) as (device, rx):
        device.setHardwareTime(0)
        deadline = time.monotonic() + 3.0
        ret = ELEMS
        while ret != soapy.SOAPY_SDR_STREAM_ERROR:
            assert time.monotonic() < deadline, "the error was taken for an old one"
            ret = read(device, rx).ret


def test_a_stream_that_stopped_after_another_client_set_the_clock_back_says_so(tmp_path):
    # Without a stream, nothing tells the module that the clock was set. In one
    # process, SoapySDR would hand out the same device again.
    set_clock = ("import SoapySDR, sys\n"
                 "SoapySDR.Device(sys.argv[1]).setHardwareTime(0)\n")
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"), "--fail-after", "300")
    try:
        args = f"driver=plutosky,addr=127.0.0.1,port={daemon.port}"
        device = soapy.Device(args)
        device.setHardwareTime(100 * 1000000000)
        subprocess.run([sys.executable, "-c", set_clock, args], check=True, timeout=RUN_TIMEOUT_S)
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        deadline = time.monotonic() + 3.0
        while read(device, rx).ret != soapy.SOAPY_SDR_STREAM_ERROR:
            assert time.monotonic() < deadline, "the error was taken for an old one"
        device.closeStream(rx)
        del device
    finally:
        daemon.stop()


@pytest.mark.parametrize("deactivate,ahead_ms", [
    (True, None), (True, 50), (True, -5), (False, None), (False, 50),
], ids=["at_once", "timed", "late", "running_at_once", "running_timed"])
def test_packets_of_the_run_before_do_not_reach_the_next(tmp_path, deactivate, ahead_ms):
    left_over = 100
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-leftover", str(left_over)) as (device, rx):
        last = read_packets(device, rx, 200)[-1][1]
        if deactivate:
            assert device.deactivateStream(rx) == 0
            time.sleep(0.05)
        if ahead_ms is None:
            device.activateStream(rx)
        else:
            device.activateStream(rx, soapy.SOAPY_SDR_HAS_TIME,
                                  device.getHardwareTime() + ahead_ms * 1000000)
        seen = read_packets(device, rx, 200)
        assert holes(seen) == []
        assert seen[0][1] > last + left_over * ELEMS


@pytest.mark.parametrize("late_ms", [1, 5])
def test_a_start_that_has_just_passed_takes_no_packets_from_before_it(tmp_path, late_ms):
    """The last run still ran at the time that this one was to start at."""
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-leftover", "20", "--rate", "1000000",
                "--max-pps", "0") as (device, rx):
        for _ in range(100):
            assert read(device, rx).ret == ELEMS
        now = device.getHardwareTime()
        device.activateStream(rx, soapy.SOAPY_SDR_HAS_TIME, now - late_ms * 1000000)
        first = read(device, rx)
        assert first.ret == ELEMS and first.timeNs >= now
        assert [read(device, rx).ret for _ in range(40)] == [ELEMS] * 40


@pytest.mark.parametrize("ahead_ms", [None, 100], ids=["at_once", "timed"])
def test_a_clock_set_back_during_a_run_leaves_no_packets_of_it(tmp_path, ahead_ms):
    """Some of those are stamped later than anything of the new run, some earlier."""
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-leftover", "20", "--rate", "1000000",
                "--max-pps", "0", clock_s=100) as (device, rx):
        for _ in range(100):
            assert read(device, rx).ret == ELEMS
        device.setHardwareTime(0)
        time.sleep(0.005)
        begins = device.getHardwareTime()
        if ahead_ms is None:
            device.activateStream(rx)
        else:
            begins += ahead_ms * 1000000
            device.activateStream(rx, soapy.SOAPY_SDR_HAS_TIME, begins)
        first = read(device, rx)
        assert first.ret == ELEMS and first.timeNs >= begins
        assert [read(device, rx).ret for _ in range(40)] == [ELEMS] * 40


@pytest.mark.parametrize("change", ["clock_set_back", "slower_rate"])
def test_packets_of_a_run_on_another_clock_do_not_reach_the_next(tmp_path, change):
    """Those are stamped later than anything of the new run."""
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--rx-leftover", "100", clock_s=100) \
            as (device, rx):
        read_packets(device, rx, 200)
        assert device.deactivateStream(rx) == 0
        slower = 1 if change == "clock_set_back" else 2
        if change == "clock_set_back":
            device.setHardwareTime(0)
        else:
            device.setSampleRate(soapy.SOAPY_SDR_RX, 0, RATE_HZ / slower)
        began = device.getHardwareTime() * RATE_HZ / 1e9
        device.activateStream(rx)
        seen = read_packets(device, rx, 200)
        assert {kind for kind, _ in seen} == {"data"}
        steps = {after[1] - before[1] for before, after in zip(seen, seen[1:])}
        assert steps == {ELEMS * slower}
        assert began - 1 <= seen[0][1] <= began + RATE_HZ / 2


def test_a_clock_set_back_between_two_runs_loses_no_samples(tmp_path):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, clock_s=100) as (device, rx):
        read_packets(device, rx, 30)
        assert device.deactivateStream(rx) == 0
        device.setHardwareTime(0)
        device.activateStream(rx)
        now = device.getHardwareTime()
        seen = read_packets(device, rx, 100)
        assert holes(seen) == []
        assert seen[0][1] <= now * RATE_HZ / 1e9 + 1


def test_a_late_report_of_the_run_before_does_not_stop_the_next(tmp_path):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--fail-after", "300", "--report-delay", "200") \
            as (device, rx):
        time.sleep(0.4)
        device.activateStream(rx)
        read_until = time.monotonic() + 0.6
        while time.monotonic() < read_until:
            assert read(device, rx).ret != soapy.SOAPY_SDR_STREAM_ERROR


@pytest.mark.parametrize("deactivate", [True, False], ids=["deactivated", "active"])
def test_a_receive_stream_that_stopped_says_so_until_it_restarts(tmp_path, deactivate):
    with opened(tmp_path, soapy.SOAPY_SDR_RX, "--fail-after", "100") as (device, rx):
        ret = ELEMS
        while ret == ELEMS:
            ret = read(device, rx).ret
        # The queued packets come first, and then the error instead of a time-out.
        assert ret == soapy.SOAPY_SDR_STREAM_ERROR
        assert read(device, rx).ret == soapy.SOAPY_SDR_STREAM_ERROR
        assert device.readStreamStatus(rx, timeoutUs=0).ret == soapy.SOAPY_SDR_STREAM_ERROR
        if deactivate:
            assert device.deactivateStream(rx) == 0
        device.activateStream(rx)
        assert holes(read_packets(device, rx, 100)) == []


@pytest.mark.parametrize("deactivate", [True, False], ids=["deactivated", "active"])
def test_a_transmit_stream_that_stopped_says_so_until_it_restarts(tmp_path, deactivate):
    with opened(tmp_path, soapy.SOAPY_SDR_TX, "--fail-after", "100") as (device, tx):
        chunk = np.zeros(10000, dtype=np.complex64)

        def write(flags=0):
            return device.writeStream(tx, [chunk], len(chunk), flags, 0, 1000000).ret

        deadline = time.monotonic() + RUN_TIMEOUT_S
        ret = len(chunk)
        while ret == len(chunk):
            assert time.monotonic() < deadline, "writes go on after the stream stopped"
            ret = write()
        # Samples that went out before the error arrived count as written.
        if ret >= 0:
            ret = write()
        assert ret == soapy.SOAPY_SDR_STREAM_ERROR
        assert write() == soapy.SOAPY_SDR_STREAM_ERROR
        if deactivate:
            started = time.monotonic()
            assert device.deactivateStream(tx) == 0
            assert time.monotonic() - started < 0.5
        device.activateStream(tx)
        assert write(soapy.SOAPY_SDR_END_BURST) == len(chunk)
        while True:
            status = device.readStreamStatus(tx, timeoutUs=2000000)
            assert status.ret != soapy.SOAPY_SDR_TIMEOUT
            if status.ret == 0 and status.flags & soapy.SOAPY_SDR_END_BURST:
                break


def test_a_parked_stream_that_stopped_starts_again(tmp_path):
    with opened(tmp_path, soapy.SOAPY_SDR_TX, "--fail-after", "150") as (device, tx):
        chunk = np.zeros(1000, dtype=np.complex64)
        assert device.writeStream(tx, [chunk], 1000, soapy.SOAPY_SDR_END_BURST, 0, 100000).ret == 1000
        assert device.deactivateStream(tx) == 0
        time.sleep(0.3)
        device.activateStream(tx)
        assert device.writeStream(tx, [chunk], 1000, soapy.SOAPY_SDR_END_BURST, 0, 100000).ret == 1000
        acks = 0
        while acks < 2:
            status = device.readStreamStatus(tx, timeoutUs=2000000)
            assert status.ret != soapy.SOAPY_SDR_TIMEOUT, acks
            acks += status.ret == 0 and bool(status.flags & soapy.SOAPY_SDR_END_BURST)


# Programs pass such values to wait for ever. In nanoseconds they overflow.
@pytest.mark.parametrize("timeout_us", [2 ** 63 - 1, 2 ** 62], ids=["longest", "half"])
def test_a_huge_timeout_waits(tmp_path, timeout_us):
    with opened(tmp_path, soapy.SOAPY_SDR_RX) as (device, rx):
        device.activateStream(rx, soapy.SOAPY_SDR_HAS_TIME, device.getHardwareTime() + 200000000)
        chunk = np.zeros(ELEMS, dtype=np.complex64)
        assert device.readStream(rx, [chunk], ELEMS, timeoutUs=timeout_us).ret == ELEMS

    with opened(tmp_path, soapy.SOAPY_SDR_TX, "--window", "32") as (device, tx):
        flags = soapy.SOAPY_SDR_HAS_TIME | soapy.SOAPY_SDR_END_BURST
        # Nothing to report until the burst has played, and then more than the
        # board takes in before it plays the first sample.
        for elems in (ELEMS, 400 * ELEMS):
            chunk = np.zeros(elems, dtype=np.complex64)
            assert device.writeStream(tx, [chunk], elems, flags,
                                      device.getHardwareTime() + 200000000, timeout_us).ret == elems
            assert device.readStreamStatus(tx, timeoutUs=timeout_us).ret != soapy.SOAPY_SDR_TIMEOUT


@pytest.mark.parametrize("timeout_us", [-1, -10 ** 16])
def test_a_negative_timeout_does_not_wait(tmp_path, timeout_us):
    with opened(tmp_path, soapy.SOAPY_SDR_RX) as (device, rx):
        device.activateStream(rx, soapy.SOAPY_SDR_HAS_TIME, device.getHardwareTime() + 500000000)
        chunk = np.zeros(ELEMS, dtype=np.complex64)
        assert device.readStream(rx, [chunk], ELEMS, timeoutUs=timeout_us).ret \
            == soapy.SOAPY_SDR_TIMEOUT
        assert device.readStreamStatus(rx, timeoutUs=timeout_us).ret == soapy.SOAPY_SDR_TIMEOUT
