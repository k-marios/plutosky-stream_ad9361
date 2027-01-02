"""What the module does for programs written for UHD, and only for those.

SoapyUHD opens a device with type=soapy, and so does this, so it needs neither UHD
nor SoapyUHD. tools/tests/test_uhd.py goes through both.

Runs the module through the SoapySDR Python bindings against
tools/fake_daemon.py, like test_session_recovery.py.
"""

import contextlib
import sys
import time

import pytest

from test_device_open import fake_daemon
from test_session_recovery import TOOLS

soapy = pytest.importorskip("SoapySDR")
np = pytest.importorskip("numpy")
pytest.importorskip("grpc")

sys.path.insert(0, str(TOOLS))

import control  # noqa: E402

RX, TX = soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX
END, TIMED = soapy.SOAPY_SDR_END_BURST, soapy.SOAPY_SDR_HAS_TIME
RATE_HZ = 1000000
BLOCK = 1000
# The simulated board checks every sample in Python. A slow computer has more time for
# that at this rate.
SLOW_RATE_HZ = 600000
MS = 1000000  # in ns
EVENTS_S = 0.4


@contextlib.contextmanager
def opened(tmp_path, *daemon_args, args="", uhd=True, rate_hz=RATE_HZ):
    """A device as a UHD program gets it, and a client that sees the board itself."""
    with fake_daemon(tmp_path, "--max-pps", "0", *daemon_args) as daemon, \
            control.ControlClient("127.0.0.1", daemon.port, client="observer") as board:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}"
                              + (",type=soapy" if uhd else "") + args)
        for direction in (RX, TX):
            device.setSampleRate(direction, 0, rate_hz)
        yield device, board, daemon
        del device


@pytest.fixture
def logs():
    lines = []
    soapy.registerLogHandler(lambda level, message: lines.append(message))
    try:
        yield lines
    finally:
        soapy.registerLogHandler(None)


def value(board, what, direction, channel=0):
    return board.request("get_" + what, dir="rx" if direction == RX else "tx", chan=channel)


# Gain, tuning and the other controls

def test_the_gain_has_a_name(tmp_path):
    with opened(tmp_path) as (device, board, _):
        for direction, low, high in ((RX, -10, 73), (TX, 0, 89.75)):
            assert list(device.listGains(direction, 0)) == ["PGA"]
            span = device.getGainRange(direction, 0, "PGA")
            assert (span.minimum(), span.maximum()) == (low, high)
            device.setGain(direction, 1, "PGA", 40)
            assert device.getGain(direction, 1, "PGA") == 40
            assert device.getGain(direction, 0, "PGA") != 40
            # A program that names the stage expects its limits to hold.
            for asked, expected in ((1000, high), (-1000, low)):
                device.setGain(direction, 1, "PGA", asked)
                assert device.getGain(direction, 1, "PGA") == max(expected, -1)
            with pytest.raises(RuntimeError, match="must be a number"):
                device.setGain(direction, 1, "PGA", float("nan"))
            with pytest.raises(RuntimeError, match="no named gain element LNA"):
                device.setGain(direction, 1, "LNA", 10)


def test_a_transmit_gain_reaches_the_board_with_the_stream(tmp_path):
    with opened(tmp_path) as (device, board, _):
        device.setGain(TX, 0, "PGA", 40)
        tx = Transmitter(device)
        tx.send(BLOCK, END)
        assert value(board, "gain", TX)["db"] == 40
        tx.close()
        assert value(board, "gain", TX)["db"] == 0
        assert device.getGain(TX, 0, "PGA") == 40


def test_a_receive_gain_ends_automatic_gain_unless_the_program_chose_it(tmp_path):
    with opened(tmp_path) as (device, board, _):
        board.request("set_gain_mode", dir="rx", chan=0, mode="slow_attack")
        # Left like that by another program. UHD would warn that a gain is ignored.
        assert device.getGainMode(RX, 0) is False
        assert value(board, "gain_mode", RX)["mode"] == "slow_attack"
        device.setGain(RX, 0, "PGA", 25)
        assert value(board, "gain_mode", RX)["mode"] == "manual"
        assert value(board, "gain", RX)["db"] == 25

        device.setGainMode(RX, 0, True)
        assert device.getGainMode(RX, 0) is True
        device.setGain(RX, 0, "PGA", 50)
        assert value(board, "gain_mode", RX)["mode"] == "slow_attack"
        device.setGainMode(RX, 0, False)
        device.setGain(RX, 0, "PGA", 50)
        assert value(board, "gain", RX)["db"] == 50
        assert device.getGainMode(TX, 0) is False


@pytest.mark.parametrize("direction,sign", [(RX, 1), (TX, -1)], ids=["rx", "tx"])
def test_an_lo_offset_ends_at_the_frequency_asked_for(tmp_path, direction, sign):
    # UHD tunes the LO beside the frequency and has the USRP shift the samples back.
    with opened(tmp_path) as (device, board, _):
        assert list(device.listFrequencies(direction, 0)) == ["RF", "BB"]
        device.setFrequency(direction, 0, "RF", 1.002e9)
        assert device.getFrequency(direction, 0, "RF") == 1.002e9
        device.setFrequency(direction, 0, "BB", sign * 2e6)
        assert value(board, "frequency", direction)["hz"] == 1e9
        # UHD works the frequency out from these two.
        assert device.getFrequency(direction, 0, "RF") == 1.002e9
        assert device.getFrequency(direction, 0, "BB") == sign * 2e6
        assert device.getFrequency(direction, 0) == 1e9
        # The next tuning starts anew, and the rest of a hertz moves nothing.
        device.setFrequency(direction, 0, "RF", 2e9)
        assert device.getFrequency(direction, 0, "BB") == 0
        device.setFrequency(direction, 0, "BB", 0.25)
        assert value(board, "frequency", direction)["hz"] == 2e9
        assert device.getFrequency(direction, 0, "BB") == 0
        # The LO cannot leave its range that way either.
        device.setFrequency(direction, 0, "RF", 70e6)
        device.setFrequency(direction, 0, "BB", sign * 5e6)
        assert device.getFrequency(direction, 0, "RF") == 70e6
        assert device.getFrequency(direction, 0, "BB") == 0


def test_the_antenna_names_of_a_usrp_are_accepted(tmp_path):
    with opened(tmp_path) as (device, _, _):
        for direction, name in ((RX, "A_BALANCED"), (TX, "A")):
            for asked in ("TX/RX", "RX2", "RX1", name):
                device.setAntenna(direction, 0, asked)
                assert device.getAntenna(direction, 0) == name
            assert list(device.listAntennas(direction, 0)) == [name]
            with pytest.raises(RuntimeError, match="unknown antenna"):
                device.setAntenna(direction, 0, "CAL")


def test_a_bandwidth_out_of_range_becomes_the_nearest(tmp_path, logs):
    with opened(tmp_path) as (device, _, _):
        for direction in (RX, TX):
            device.setBandwidth(direction, 0, 100e6)
            assert device.getBandwidth(direction, 0) == 56e6
            # What GNU Radio sets when the field is left alone.
            device.setBandwidth(direction, 0, 0)
            assert device.getBandwidth(direction, 0) == 56e6
            device.setBandwidth(direction, 0, 1000)
            assert device.getBandwidth(direction, 0) == 200e3
    assert sum("out of range" in line for line in logs) == 4


def test_the_board_does_not_go_by_its_serial(tmp_path):
    # Some programs look for a model such as X3 in this name.
    with opened(tmp_path, "--serial", "00B200X310") as (device, _, _):
        assert device.getHardwareKey() == "PlutoSky R1"
    with opened(tmp_path, args=",hardware=B210") as (device, _, _):
        assert device.getHardwareKey() == "B210"


def test_clock_arguments_are_taken_or_refused(tmp_path):
    good = ",clock_source=internal,time_source=none,master_clock_rate=30.72e6"
    with opened(tmp_path, args=good) as (device, _, _):
        assert device.getMasterClockRate() == 30.72e6
    # SoapySDR hands out a device that is already open.
    with fake_daemon(tmp_path) as daemon:
        for bad, message in (("clock_source=external", "clock source external"),
                             ("time_source=gpsdo", "time source gpsdo"),
                             ("master_clock_rate=fast", "invalid master_clock_rate")):
            with pytest.raises(RuntimeError, match=message):
                soapy.Device(f"driver=plutosky,type=soapy,addr=127.0.0.1,port={daemon.port},{bad}")


def test_a_stream_whose_rate_was_replaced_says_so(tmp_path):
    with opened(tmp_path) as (device, _, _):
        device.setSampleRate(RX, 0, 5e6)
        device.setSampleRate(TX, 0, 1.92e6)
        assert device.getSampleRate(RX, 0) == 1.92e6
        with pytest.raises(RuntimeError, match="rx rate 5000000 Hz .* set the rx rate again"):
            device.setupStream(RX, soapy.SOAPY_SDR_CF32, [0])


def test_other_programs_see_none_of_it(tmp_path):
    with opened(tmp_path, uhd=False) as (device, board, _):
        for direction in (RX, TX):
            assert list(device.listGains(direction, 0)) == []
            assert list(device.listFrequencies(direction, 0)) == ["RF"]
            with pytest.raises(RuntimeError, match="no named gain element"):
                device.setGain(direction, 0, "PGA", 10)
            with pytest.raises(RuntimeError):
                device.setFrequency(direction, 0, "BB", 1e6)
            with pytest.raises(RuntimeError, match="unknown antenna"):
                device.setAntenna(direction, 0, "RX2")
            with pytest.raises(RuntimeError):
                device.setBandwidth(direction, 0, 100e6)
        board.request("set_gain_mode", dir="rx", chan=0, mode="slow_attack")
        assert device.getGainMode(RX, 0) is True
        assert device.getHardwareKey() == "FAKE0001"
        with pytest.raises(RuntimeError):
            device.setTimeSource("none")


# Finding the board

def test_a_search_names_the_board_whatever_it_was_given(tmp_path):
    # UHD shares a device between the blocks of a program by this name.
    with opened(tmp_path) as (_, _, daemon):
        args = f"driver=plutosky,addr=127.0.0.1,port={daemon.port}"
        names = {soapy.Device.enumerate(args + more)[0]["resource"]
                 for more in (",type=soapy", ",type=soapy,wire=cs8", ",type=soapy,hardware=B200")}
        assert names == {f"plutosky FAKE0001 127.0.0.1:{daemon.port}"}
        assert "resource" not in dict(soapy.Device.enumerate(args)[0])


@pytest.mark.parametrize("wrong,message", [
    ("addr=127.0.0.1,port=1", "cannot reach 127.0.0.1"),
    ("addr=127.0.0.1,port=x", "invalid port"),
    ("addr=127.0.0.1,port=%d,serial=OTHER", "has serial FAKE0001, not OTHER"),
    ("discovery_port=x", "invalid discovery_port"),
    ("discovery_port=1", "no board answered the search"),
    ("discovery_port=1,serial=OTHER", "no board with serial OTHER"),
    ("addr0=127.0.0.1,addr1=127.0.0.2", "one UHD device holds one board")])
def test_a_search_says_why_it_finds_nothing(tmp_path, logs, wrong, message):
    # UHD itself says only that there is no device.
    with opened(tmp_path) as (_, _, daemon):
        args = "driver=plutosky," + (wrong % daemon.port if "%d" in wrong else wrong)
        logs.clear()
        assert len(soapy.Device.enumerate(args + ",type=soapy")) == 0
        assert len(logs) == 1 and message in logs[0], logs
        logs.clear()
        if "addr0" not in wrong:
            assert len(soapy.Device.enumerate(args)) == 0
        # A search for any device is not about this board.
        soapy.Device.enumerate(args.replace("driver=plutosky,", "type=soapy,"))
        assert not [line for line in logs if message in line]


# Transmit

class Transmitter:
    """Calls the module for a UHD streamer as SoapyUHD does."""

    def __init__(self, device, channels=(0,)):
        self.device = device
        self.channels = len(channels)
        self.stream = device.setupStream(TX, soapy.SOAPY_SDR_CF32, list(channels))
        self.active = False

    def send(self, count, flags=0, at_ns=0):
        if not self.active:
            self.device.activateStream(self.stream)
            self.active = True
        chunk = np.full(count, 0.3, dtype=np.complex64)
        sent = 0
        while sent < count:
            result = self.device.writeStream(self.stream, [chunk[sent:]] * self.channels,
                                             count - sent, flags, at_ns, 1000000)
            assert result.ret > 0
            sent += result.ret
            flags &= ~TIMED
        if flags & END:
            self.device.deactivateStream(self.stream)
            self.active = False

    def end_burst(self):
        # A send of no samples writes nothing.
        self.send(0, END)

    def events(self, seconds=EVENTS_S):
        """What the stream reports within some time, as names."""
        names = {soapy.SOAPY_SDR_TIME_ERROR: "late", soapy.SOAPY_SDR_UNDERFLOW: "underflow"}
        seen = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            status = self.device.readStreamStatus(self.stream, timeoutUs=20000)
            if status.ret == 0:
                assert status.flags & END
                seen.append("ack")
            elif status.ret != soapy.SOAPY_SDR_TIMEOUT:
                seen.append(names[status.ret])
        return seen

    def close(self):
        if self.active:
            self.device.deactivateStream(self.stream)
        self.device.closeStream(self.stream)


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "open"])
def test_closing_the_stream_plays_what_was_sent(tmp_path, ended):
    # Many UHD programs let go of the streamer right after the last send.
    samples = 150000
    with opened(tmp_path, rate_hz=SLOW_RATE_HZ) as (device, board, _):
        tx = Transmitter(device)
        tx.send(samples, END if ended else 0)
        tx.close()
        report = board.request("tx_report")
    assert report["samples"] == samples
    assert report["unplayed"] == 0 and report["bursts"] == 1


def test_closing_does_not_wait_for_a_board_that_stopped(tmp_path):
    with opened(tmp_path, "--fail-after", "100") as (device, _, _):
        tx = Transmitter(device)
        tx.send(BLOCK, END | TIMED, device.getHardwareTime() + 5000 * MS)
        started = time.monotonic()
        tx.close()
        assert time.monotonic() - started < 2


def test_other_programs_close_at_once(tmp_path):
    with opened(tmp_path, uhd=False) as (device, _, _):
        tx = Transmitter(device)
        tx.send(BLOCK, END | TIMED, device.getHardwareTime() + 3000 * MS)
        started = time.monotonic()
        tx.close()
        assert time.monotonic() - started < 1


def test_the_transmitter_stays_off_until_there_are_samples(tmp_path):
    with opened(tmp_path) as (device, _, daemon):
        device.setGain(TX, 0, "PGA", 40)
        tx = Transmitter(device)
        tx.end_burst()
        assert tx.events(0.1) == []
        assert "start_stream" not in daemon.text()
        tx.send(BLOCK, END)
        assert tx.events() == ["ack"]
        assert daemon.text().count("start_stream") == 1
        tx.close()


def test_a_late_burst_is_reported_late_and_not_as_sent(tmp_path):
    with opened(tmp_path) as (device, _, _):
        tx = Transmitter(device)
        tx.send(2 * BLOCK, END | TIMED, device.getHardwareTime() - 50 * MS)
        seen = tx.events()
        assert seen and set(seen) == {"late"}
        # Ended with a send of its own, which a program waits for.
        tx.send(2 * BLOCK, TIMED, device.getHardwareTime() - 50 * MS)
        tx.end_burst()
        seen = tx.events()
        assert seen[-1] == "ack" and seen[0] == "late" and seen.count("ack") == 1
        # One in time is reported as before.
        tx.send(2 * BLOCK, END | TIMED, device.getHardwareTime() + 50 * MS)
        assert tx.events() == ["ack"]
        tx.close()


def ahead(device, ms):
    return device.getHardwareTime() + int(ms * MS)


def in_parts(tx, at_ns):
    """A burst of 2 ms in four sends, of which only the first has a time."""
    for part in range(4):
        tx.send(BLOCK // 2, (END if part == 3 else 0) | (0 if part else TIMED), at_ns)


def test_timed_bursts_are_in_time_again_after_a_stall(tmp_path):
    # Each is ended by a send of its own, and must not take longer when it is late.
    period_ms, lead_ms, bursts, stalled = 5, 4, 80, 10
    with opened(tmp_path) as (device, board, _):
        tx = Transmitter(device)
        first = ahead(device, 50)
        for k in range(bursts):
            at_ns = first + k * period_ms * MS
            while device.getHardwareTime() < at_ns - lead_ms * MS:
                time.sleep(0.0005)
            if k == stalled:
                time.sleep(0.03)
            tx.send(BLOCK, TIMED, at_ns)
            tx.end_burst()
        seen = tx.events()
        assert seen.count("ack") == bursts
        report = board.request("tx_report")
        # A burst takes three packets.
        assert 0 < report["late"] < 3 * bursts / 2
        assert ahead(device, 0) - EVENTS_S * 1000 * MS < at_ns + 50 * MS
        tx.close()


def test_a_late_burst_leaves_the_next_ones_alone(tmp_path):
    with opened(tmp_path) as (device, board, _):
        tx = Transmitter(device)
        tx.send(BLOCK, END)
        assert tx.events() == ["ack"]
        tx.send(BLOCK // 2, END | TIMED, ahead(device, -5))
        assert "late" in tx.events(0.03)
        before = board.request("tx_report")
        first = ahead(device, 8)
        for k in range(4):
            in_parts(tx, first + 5 * k * MS)
        assert [name for name in tx.events() if name != "late"] == ["ack"] * 4
        report = board.request("tx_report")
        assert report["late"] == before["late"] and report["tick_gaps"] == before["tick_gaps"]
        tx.close()


def test_a_burst_that_begins_late_leaves_the_next_ones_alone(tmp_path):
    with opened(tmp_path) as (device, board, _):
        tx = Transmitter(device)
        tx.send(BLOCK, END)
        assert tx.events() == ["ack"]
        first = ahead(device, -2)
        in_parts(tx, first)
        for k in (1, 2):
            tx.send(2 * BLOCK, END | TIMED, first + (2 + 5 * k) * MS)
        assert tx.events().count("ack") == 3
        # Only packets of the first one.
        assert board.request("tx_report")["late"] <= 4
        tx.close()


@pytest.mark.parametrize("samples", [100, 3 * BLOCK])
def test_each_pause_in_a_burst_is_an_underflow(tmp_path, samples):
    with opened(tmp_path) as (device, _, _):
        tx = Transmitter(device)
        for _ in range(3):
            for count in (5 * BLOCK, samples):
                tx.send(count)
                time.sleep(0.1)
            tx.end_burst()
            assert tx.events(0.1) == ["underflow", "underflow", "ack"]
        tx.close()


def test_a_burst_is_acknowledged_also_if_the_board_does_not_stop(tmp_path):
    with opened(tmp_path, "--refuse", "stop_stream:1") as (device, _, _):
        tx = Transmitter(device)
        tx.send(5 * BLOCK)
        time.sleep(0.1)
        tx.end_burst()
        assert tx.events() == ["underflow", "ack"]
        tx.send(BLOCK, END)
        assert tx.events() == ["ack"]
        tx.close()


@pytest.mark.parametrize("samples", [8, 15, 16])
def test_a_late_burst_shorter_than_a_wire_block_is_reported(tmp_path, samples):
    # bfp8 packs 16 samples into a block. The module holds fewer until the burst ends.
    with opened(tmp_path, args=",wire=bfp8") as (device, _, _):
        tx = Transmitter(device)
        for lead_ms, told in ((30, ["ack"]), (-30, ["late", "ack"]), (30, ["ack"])):
            tx.send(samples, TIMED, ahead(device, lead_ms))
            tx.end_burst()
            assert tx.events() == told
        tx.close()


def test_a_burst_gets_the_lead_that_the_way_to_the_board_needs(tmp_path):
    # Each packet takes longer to the board than the short lead with which a burst goes
    # on after a stall.
    with opened(tmp_path, "--tx-latency", "4") as (device, board, _):
        tx = Transmitter(device)
        start = time.monotonic()
        tx.send(BLOCK, TIMED, device.getHardwareTime() + 7 * MS // 2)
        for sent in range(1, 2000):
            time.sleep(max(0.0, start + sent * BLOCK / RATE_HZ - time.monotonic()))
            tx.send(BLOCK)
            if sent == 1000:
                late = board.request("tx_report")["late"]
        tx.end_burst()
        # With the short lead all of them are late. A computer that stalls can make a few
        # late later on too.
        assert late < 500 and board.request("tx_report")["late"] - late < 100
        tx.close()


# The module stops a stream itself when nothing is written for a second.
@pytest.mark.parametrize("pause_s", [0.0, 0.15, 1.4])
def test_a_burst_ended_too_late_is_still_acknowledged(tmp_path, pause_s):
    with opened(tmp_path, rate_hz=SLOW_RATE_HZ) as (device, _, _):
        tx = Transmitter(device)
        tx.send(10 * BLOCK)
        time.sleep(pause_s)
        tx.end_burst()
        seen = tx.events()
        assert seen == (["underflow", "ack"] if pause_s else ["ack"])
        tx.end_burst()
        assert tx.events(0.1) == []
        tx.send(BLOCK, END)
        assert tx.events() == ["ack"]
        tx.close()


def test_each_channel_of_a_burst_is_acknowledged(tmp_path):
    with opened(tmp_path) as (device, _, _):
        tx = Transmitter(device, [0, 1])
        for _ in range(2):
            tx.send(BLOCK, END)
            masks = []
            for _ in range(2):
                status = device.readStreamStatus(tx.stream, timeoutUs=1000000)
                assert status.ret == 0 and status.flags & END
                masks.append(status.chanMask)
            assert masks == [1, 2]
        assert tx.events(0.1) == []
        tx.close()


@pytest.mark.parametrize("timed", [False, True], ids=["untimed", "timed"])
def test_a_burst_goes_on_after_a_pause_with_one_underflow(tmp_path, timed):
    with opened(tmp_path, rate_hz=SLOW_RATE_HZ) as (device, board, _):
        tx = Transmitter(device)
        tx.send(20 * BLOCK, TIMED if timed else 0, device.getHardwareTime() + 20 * MS)
        time.sleep(0.15)
        for _ in range(20):
            tx.send(BLOCK)
        tx.send(BLOCK, END)
        assert tx.events() == ["underflow", "ack"]
        report = board.request("tx_report")
        assert report["late"] == 0 and report["samples"] == 41 * BLOCK
        tx.close()


def test_a_burst_costs_no_request_to_the_board(tmp_path):
    # Short bursts one after the other would come too late.
    with opened(tmp_path, "--delay", "get_sample_rate:100") as (device, _, _):
        tx = Transmitter(device)
        tx.send(BLOCK, END)
        started = time.monotonic()
        for _ in range(20):
            tx.send(BLOCK, END)
        assert time.monotonic() - started < 1
        assert tx.events(1.0) == ["ack"] * 21
        tx.close()


def test_events_wait_for_a_program_that_reads_them_late(tmp_path):
    bursts = 200
    with opened(tmp_path) as (device, _, _):
        tx = Transmitter(device)
        for _ in range(bursts):
            tx.send(100, END)
        time.sleep(0.3)
        assert tx.events() == ["ack"] * bursts
        tx.close()


# Receive

def read(device, rx, count, timeout_us=200000):
    chunk = np.zeros(count, dtype=np.complex64)
    return device.readStream(rx, [chunk], count, timeoutUs=timeout_us)


def read_all(device, rx):
    """The number of samples up to the end of the burst."""
    got = 0
    while True:
        result = read(device, rx, BLOCK)
        assert result.ret >= 0, soapy.errToStr(result.ret)
        got += result.ret
        if result.flags & END:
            return got


@pytest.mark.parametrize("uhd", [True, False], ids=["uhd", "soapy"])
def test_samples_from_before_the_stop_can_be_read(tmp_path, uhd):
    with opened(tmp_path, uhd=uhd) as (device, _, _):
        rx = device.setupStream(RX, soapy.SOAPY_SDR_CF32, [0])
        for _ in range(2):
            device.activateStream(rx)
            assert read(device, rx, BLOCK).ret > 0
            time.sleep(0.1)
            device.deactivateStream(rx)
            if uhd:
                assert read_all(device, rx) > 50 * BLOCK
            assert read(device, rx, BLOCK, 10000).ret in (soapy.SOAPY_SDR_TIMEOUT,
                                                          soapy.SOAPY_SDR_STREAM_ERROR)
        device.closeStream(rx)


def test_a_stop_ends_the_burst_when_all_samples_are_read(tmp_path):
    with opened(tmp_path) as (device, _, _):
        rx = device.setupStream(RX, soapy.SOAPY_SDR_CF32, [0])
        # Starts far ahead, so there is nothing to read.
        device.activateStream(rx, TIMED, device.getHardwareTime() + 5000 * MS)
        device.deactivateStream(rx)
        assert read_all(device, rx) == 0
        assert read(device, rx, BLOCK, 10000).ret == soapy.SOAPY_SDR_TIMEOUT
        device.closeStream(rx)


def test_a_receive_command_that_replaces_another_is_reported_once(tmp_path, logs):
    with opened(tmp_path) as (device, _, _):
        rx = device.setupStream(RX, soapy.SOAPY_SDR_CF32, [0])

        def warnings():
            return sum("replaces the one before it" in line for line in logs)

        for _ in range(2):
            device.activateStream(rx, 0, 0, 3 * BLOCK)
            assert read_all(device, rx) == 3 * BLOCK
        assert warnings() == 0
        for _ in range(3):
            device.activateStream(rx, 0, 0, 3 * BLOCK)
        assert read_all(device, rx) == 3 * BLOCK
        assert warnings() == 1
        device.closeStream(rx)
