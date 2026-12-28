"""iq_verify's verdicts on synthetic captures whose content is known."""

import json
import re

import numpy as np
import pytest

import iq_verify

PSS_PERIOD = 9600
PSS_CAPTURE = 100 * PSS_PERIOD
FM_RATE = 2_500_000
FM_SAMPLES = FM_RATE // 2
RECV_SAMPLES = 64 * 481


def noise(count, level):
    rng = np.random.default_rng(1)
    return level * (rng.standard_normal(count) + 1j * rng.standard_normal(count))


def run(tmp_path, monkeypatch, capsys, iq, *options):
    raw = np.empty(2 * len(iq), dtype=np.int16)
    raw[0::2] = np.round(iq.real * iq_verify.CS16_FULL_SCALE)
    raw[1::2] = np.round(iq.imag * iq_verify.CS16_FULL_SCALE)
    raw.tofile(str(tmp_path / "capture.sc16"))
    monkeypatch.setattr("sys.argv", ["iq_verify.py", *options, str(tmp_path / "capture")])
    iq_verify.main()
    return capsys.readouterr().out


def cell(root=25):
    iq = noise(PSS_CAPTURE, 0.01)
    symbol = 0.05 * iq_verify.pss_time_domain(root)
    for start in range(1000, PSS_CAPTURE - len(symbol), PSS_PERIOD):
        iq[start:start + len(symbol)] += symbol
    return iq


@pytest.fixture
def analyze(tmp_path, monkeypatch, capsys):
    return lambda iq: run(tmp_path, monkeypatch, capsys, iq, "analyze", "--rate", "1920000",
                          "--pss-offsets", "0")


@pytest.fixture
def fm(tmp_path, monkeypatch, capsys):
    return lambda iq, offset: run(tmp_path, monkeypatch, capsys, iq, "fm", "--rate",
                                  str(FM_RATE), "--fm-offset=%d" % offset)


def test_a_capture_without_loss_is_ok(analyze):
    text = analyze(cell())
    assert "100 of the 100 expected" in text
    assert "no sample loss seen" in text
    assert "PSS PERIOD OK" in text


@pytest.mark.parametrize("at", [0.03, 0.29, 0.5, 0.985])
@pytest.mark.parametrize("lost, verdict", [(5, "FAIL"), (15, "FAIL"), (30, "UNCERTAIN"),
                                           (481, "UNCERTAIN")])
def test_lost_samples_are_never_ok(analyze, at, lost, verdict):
    start = int(at * PSS_CAPTURE)
    text = analyze(np.delete(cell(), slice(start, start + lost)))
    assert "no sample loss" not in text
    assert "PSS PERIOD OK" not in text
    assert "PSS PERIOD " + verdict in text


def test_a_few_weak_peaks_do_not_look_like_loss(analyze):
    iq = cell()
    for number in (10, 40, 41):
        start = number * PSS_PERIOD
        iq[start:start + PSS_PERIOD] = noise(PSS_PERIOD, 0.01)
    text = analyze(iq)
    assert "97 of the 100 expected" in text
    assert "PSS PERIOD OK" in text


def test_noise_in_place_of_a_weak_peak_does_not_look_like_loss():
    period = 9600
    corr = np.ones(50 * period)
    corr[100::period] = 100
    corr[100 + 20 * period] = 1
    corr[100 + 20 * period - 15] = 40
    numbers, positions, expected, reached_ends = iq_verify.track_pss(corr, 100 + 5 * period, period)
    assert expected == 50 and reached_ends
    assert list(positions - 100) == [n * period for n in range(50) if n != 20]
    assert np.all(np.diff(positions) == np.diff(numbers) * period)


def test_a_fading_cell_is_uncertain(analyze):
    iq = cell()
    iq[30 * PSS_PERIOD:50 * PSS_PERIOD] = noise(20 * PSS_PERIOD, 0.01)
    assert "PSS PERIOD UNCERTAIN" in analyze(iq)


def test_the_pss_does_not_vouch_for_the_order_of_i_and_q(analyze):
    iq = cell(29)
    text = analyze(iq.imag + 1j * iq.real)
    assert "best PSS: root 34" in text
    assert "does not check the order of I and Q" in text


def station(offset, level, pilot=19_000.0, clock_ppm=0.0):
    """An FM station, in stereo if it has a pilot, sampled with a clock that is
    fast by clock_ppm."""
    t = np.arange(FM_SAMPLES) / (FM_RATE * (1 + clock_ppm / 1e6))
    multiplex = 0.4 * np.sin(2 * np.pi * 1000 * t)
    if pilot:
        multiplex += (0.1 * np.sin(2 * np.pi * pilot * t)
                      + 0.3 * np.sin(2 * np.pi * 400 * t) * np.sin(4 * np.pi * pilot * t))
    phase = 2 * np.pi * (offset * t + np.cumsum(75_000.0 * multiplex) / FM_RATE)
    return level * np.exp(1j * phase)


def test_a_stereo_station_is_found_at_its_offset_only(fm):
    iq = station(-400_000, 0.2) + noise(FM_SAMPLES, 0.002)
    text = fm(iq, -400_000)
    assert "PILOT FOUND" in text
    assert "FM DEMOD OK" in text
    text = fm(iq, 400_000)
    assert "PILOT FOUND" not in text
    assert "FM DEMOD FAIL" in text


def test_a_strong_neighbour_does_not_replace_the_station(fm):
    noisy = noise(FM_SAMPLES, 0.0005)
    text = fm(station(400_000, 0.05) + station(-400_000, 0.5, pilot=None) + noisy, 400_000)
    assert "PILOT FOUND" in text
    text = fm(station(400_000, 0.05, pilot=None) + station(200_000, 0.1) + noisy, 400_000)
    assert "PILOT FOUND" not in text
    assert "mono" in text


@pytest.mark.parametrize("pilot, found", [(19_004.0, True), (19_050.0, False)])
def test_a_tone_near_the_pilot_is_not_taken_for_it(fm, pilot, found):
    text = fm(station(0, 0.2, pilot) + noise(FM_SAMPLES, 0.002), 0)
    assert ("PILOT FOUND" in text) == found
    assert ("FM DEMOD OK" in text) == found


@pytest.mark.parametrize("clock_ppm", [-310, -40, 0, 125, 310])
def test_the_pilot_measures_the_sample_clock(fm, clock_ppm):
    text = fm(station(0, 0.2, clock_ppm=clock_ppm) + noise(FM_SAMPLES, 0.002), 0)
    measured = int(re.search(r"PILOT FOUND: .* at ([+-]\d+) ppm", text).group(1))
    assert abs(measured - clock_ppm) <= 25


def test_a_capture_too_short_to_tell_the_pilot_is_refused(fm):
    with pytest.raises(SystemExit, match="too short"):
        fm(station(0, 0.2)[:FM_RATE // 20], 0)


def test_an_offset_outside_the_capture_is_refused(fm):
    with pytest.raises(SystemExit, match="outside the capture"):
        fm(noise(1000, 0.1), FM_RATE // 2)


@pytest.mark.filterwarnings("error")
def test_a_silent_capture_has_no_station(fm):
    text = fm(np.zeros(FM_SAMPLES, dtype=complex), 0)
    assert "nan" not in text
    assert "FM DEMOD FAIL" in text


@pytest.fixture
def check(tmp_path, monkeypatch, capsys):
    """Checks a capture with these recvs, each of which returned when its last
    sample was there, by a clock that is as good as the board's."""
    def run_check(recvs, rate):
        received = sum(recv[1] for recv in recvs)
        ends = [(recv[0] + recv[1]) / rate for recv in recvs]
        meta = {"rate": rate, "requested": received, "got": received, "requested_tick": None,
                "wall_first": ends[0], "wall_last": ends[-1], "recvs": recvs}
        (tmp_path / "capture.json").write_text(json.dumps(meta))
        monkeypatch.setattr("sys.argv", ["iq_verify.py", "check", str(tmp_path / "capture")])
        code = iq_verify.main()
        return code, capsys.readouterr().out
    return run_check


@pytest.mark.parametrize("rate, seconds", [(30_720_000, 2), (1_920_000, 2), (700_000, 1)])
def test_a_short_last_recv_does_not_change_the_measured_rate(check, rate, seconds):
    total = rate * seconds
    recvs = [[tick, min(RECV_SAMPLES, total - tick), 0] for tick in range(0, total, RECV_SAMPLES)]
    assert recvs[-1][1] < RECV_SAMPLES
    code, text = check(recvs, rate)
    assert code == 0
    assert re.search(r"\([+-]0 ppm", text), text


def half_rate_recvs(first_count, lost=0):
    """Recvs of 500 kS/s, where a sample spans two counts of the 1 MHz timebase.
    The tick is what libuhd's to_ticks rounds the time to."""
    recvs = []
    count = first_count
    for number in range(5000):
        if number == 2500:
            count += 2 * lost
        recvs.append([int(count / 2 + 0.5), 481, 0, count * 1000])
        # Every other one sits below the half by a rounding error.
        if count % 2 and number % 2:
            recvs[-1][0] -= 1
        count += 2 * 481
    return recvs


@pytest.mark.parametrize("first_count", [1000, 1001], ids=["even", "odd"])
def test_times_between_two_samples_are_no_gaps(check, first_count):
    code, text = check(half_rate_recvs(first_count), 500_000)
    assert "timestamp gaps 0 (missing 0 samples), overlaps 0" in text
    assert "CONTINUITY OK" in text
    assert code == 0


@pytest.mark.parametrize("lost", [1, 481])
def test_lost_samples_are_a_gap_wherever_the_times_lie(check, lost):
    code, text = check(half_rate_recvs(1001, lost), 500_000)
    assert "timestamp gaps 1 (missing %d samples), overlaps 0" % lost in text
    assert "CONTINUITY FAIL" in text
    assert code == 1


def test_a_capture_from_before_the_times_were_kept_can_be_checked(check):
    recvs = [[0, 481, 0], [481, 481, 0], [962 + 100, 481, 0]]
    assert "timestamp gaps 1 (missing 100 samples), overlaps 0" in check(recvs, 1_000_000)[1]


def test_a_dc_offset_is_no_correlation_of_i_and_q(analyze):
    lsb = 1 / 2048
    iq = noise(PSS_CAPTURE, 4 * lsb) + (2 + 2j) * lsb
    text = analyze(iq)
    assert abs(float(re.search(r"I/Q correlation ([+-][\d.]+)", text).group(1))) < 0.01
    # A real one still shows.
    text = analyze(iq + 1j * 0.5 * iq.real)
    assert float(re.search(r"I/Q correlation ([+-][\d.]+)", text).group(1)) > 0.3


def test_the_capture_offers_no_gain_that_it_cannot_set(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["iq_verify.py", "capture", "--args", "type=soapy",
                                     "--gain", "40", "capture"])
    with pytest.raises(SystemExit) as error:
        iq_verify.main()
    assert error.value.code == 2
    assert "--gain" in capsys.readouterr().err
