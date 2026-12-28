"""The fake daemon refuses what the board daemon refuses, with the same status, so a
test that passes against it does not lean on something no board does."""

import socket
import time

import grpc
import pytest

import control
import vita

Status = grpc.StatusCode
MTU = 1500
STATUS_WAIT_S = 2.0


@pytest.fixture
def client(daemon):
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as opened:
        opened.request("set_sample_rate", hz=1000000)
        yield opened


def refused(client, op, **values):
    with pytest.raises(control.ControlError) as error:
        client.request(op, **values)
    return error.value.code


def open_stream(client, direction="rx", chans=(0,), **values):
    return client.request("open_stream", **{
        "dir": direction, "chans": list(chans), "format": "cs12", "mtu": MTU,
        "host_ip": "127.0.0.1", "host_port": 0, **values})


def send(client, stream, packet):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(packet, (client.addr, stream["data_port"]))


def say_hello(client, stream):
    send(client, stream, vita.build_packet(stream["stream_id"],
                                           vita.PACKET_CLASS_BY_FORMAT["cs12"], 0, 0, b""))


@pytest.mark.parametrize("op, values, status", [
    ("set_frequency", {"dir": "rx", "chan": 0, "hz": 69999999}, Status.OUT_OF_RANGE),
    ("set_frequency", {"dir": "tx", "chan": 0, "hz": 6000000001}, Status.OUT_OF_RANGE),
    ("set_frequency", {"dir": "rx", "chan": 2, "hz": 900000000}, Status.NOT_FOUND),
    ("set_frequency", {"dir": "unspecified", "chan": 0, "hz": 900000000},
     Status.INVALID_ARGUMENT),
    ("get_frequency", {"dir": "rx", "chan": 7}, Status.NOT_FOUND),
    ("set_bandwidth", {"dir": "rx", "chan": 0, "hz": 199999}, Status.OUT_OF_RANGE),
    ("set_bandwidth", {"dir": "tx", "chan": 0, "hz": 56000001}, Status.OUT_OF_RANGE),
    ("set_bandwidth", {"dir": "tx", "chan": 2, "hz": 4000000}, Status.NOT_FOUND),
    ("get_bandwidth", {"dir": "tx", "chan": 2}, Status.NOT_FOUND),
    ("set_sample_rate", {"hz": 520833}, Status.OUT_OF_RANGE),
    ("set_sample_rate", {"hz": 30720001}, Status.OUT_OF_RANGE),
    ("set_gain", {"dir": "tx", "chan": 0, "db": 90.0}, Status.OUT_OF_RANGE),
    ("set_gain", {"dir": "tx", "chan": 0, "db": -0.25}, Status.OUT_OF_RANGE),
    ("set_gain", {"dir": "rx", "chan": 2, "db": 30.0}, Status.NOT_FOUND),
    ("get_gain", {"dir": "rx", "chan": 2}, Status.NOT_FOUND),
    ("set_gain_mode", {"dir": "tx", "chan": 0, "mode": "slow_attack"}, Status.UNAVAILABLE),
    ("set_gain_mode", {"dir": "rx", "chan": 2, "mode": "manual"}, Status.NOT_FOUND),
    ("set_gain_mode", {"dir": "rx", "chan": 0}, Status.INVALID_ARGUMENT),
    ("get_gain_mode", {"dir": "rx", "chan": 2}, Status.NOT_FOUND),
    ("set_antenna", {"dir": "rx", "chan": 0, "name": "LNAW"}, Status.NOT_FOUND),
    ("start_stream", {"stream_id": 1}, Status.NOT_FOUND),
    ("stop_stream", {"stream_id": 1}, Status.NOT_FOUND),
    ("close_stream", {"stream_id": 1}, Status.NOT_FOUND),
])
def test_a_request_the_board_refuses(client, op, values, status):
    assert refused(client, op, **values) == status


@pytest.mark.parametrize("values, status", [
    ({"dir": "unspecified"}, Status.INVALID_ARGUMENT),
    ({"format": "unspecified"}, Status.INVALID_ARGUMENT),
    ({"mtu": 1400}, Status.NOT_FOUND),
    ({"host_ip": "board.local"}, Status.INVALID_ARGUMENT),
    ({"host_port": 65536}, Status.INVALID_ARGUMENT),
    ({"chans": []}, Status.INVALID_ARGUMENT),
    ({"chans": [1, 0]}, Status.INVALID_ARGUMENT),
    ({"chans": [0, 0]}, Status.INVALID_ARGUMENT),
    ({"chans": [0, 2]}, Status.NOT_FOUND),
])
def test_a_stream_the_board_does_not_open(client, values, status):
    with pytest.raises(control.ControlError) as error:
        open_stream(client, **values)
    assert error.value.code == status


def test_a_change_needs_the_id_of_an_open_session(daemon):
    with grpc.insecure_channel("%s:%d" % (daemon.addr, daemon.port)) as channel:
        call = channel.unary_unary(
            control.method("SetLoopback"),
            request_serializer=lambda message: message.SerializeToString(),
            response_deserializer=control.MESSAGES["LoopbackReply"].FromString)
        for metadata, status in (([], Status.FAILED_PRECONDITION),
                                 ([(control.SESSION_METADATA_KEY, "1")],
                                  Status.FAILED_PRECONDITION),
                                 ([(control.SESSION_METADATA_KEY, "mine")],
                                  Status.INVALID_ARGUMENT)):
            with pytest.raises(grpc.RpcError) as error:
                call(control.from_dict("SetLoopbackRequest", {"on": True}), metadata=metadata)
            assert error.value.code() == status


def test_the_second_channel_is_off_above_half_the_fastest_rate(client):
    both = open_stream(client, chans=(0, 1))
    client.request("set_sample_rate", hz=20000000)
    say_hello(client, both)
    assert refused(client, "start_stream",
                   stream_id=both["stream_id"]) == Status.FAILED_PRECONDITION
    client.request("close_stream", stream_id=both["stream_id"])
    with pytest.raises(control.ControlError) as error:
        open_stream(client, chans=(1,))
    assert error.value.code == Status.FAILED_PRECONDITION
    first = open_stream(client, chans=(0,))
    client.request("close_stream", stream_id=first["stream_id"])
    client.request("set_sample_rate", hz=15360000)
    both = open_stream(client, chans=(0, 1))
    client.request("close_stream", stream_id=both["stream_id"])


def test_the_state_of_a_stream_decides_what_it_can_do(client):
    stream = open_stream(client)["stream_id"]
    assert refused(client, "stop_stream", stream_id=stream) == Status.ABORTED
    # Nobody said hello.
    assert refused(client, "start_stream", stream_id=stream) == Status.ABORTED


def test_a_running_stream_does_not_start_again(client):
    stream = open_stream(client)
    say_hello(client, stream)
    client.request("start_stream", stream_id=stream["stream_id"])
    began = time.monotonic()
    assert refused(client, "start_stream",
                   stream_id=stream["stream_id"]) == Status.FAILED_PRECONDITION
    assert refused(client, "set_sample_rate", hz=2000000) == Status.FAILED_PRECONDITION
    assert time.monotonic() - began < 1.0
    client.request("stop_stream", stream_id=stream["stream_id"])


def test_a_direction_has_one_stream(client):
    for direction in ("rx", "tx"):
        open_stream(client, direction)
    for direction in ("rx", "tx"):
        with pytest.raises(control.ControlError, match="already open") as error:
            open_stream(client, direction)
        assert error.value.code == Status.FAILED_PRECONDITION


@pytest.mark.parametrize("chans, samples", [((0,), 481), ((1,), 481), ((0, 1), 480)])
def test_a_packet_holds_as_many_samples_of_each_channel(client, chans, samples):
    assert open_stream(client, chans=chans)["samples_per_packet"] == samples


def test_the_automatic_gain_control_owns_the_receive_gain(daemon_with):
    daemon = daemon_with()
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        assert client.request("get_gain_mode", dir="rx", chan=0)["mode"] == "slow_attack"
        assert client.request("get_gain_mode", dir="tx", chan=0)["mode"] == "manual"
        before = client.request("get_gain", dir="rx", chan=0)["db"]
        assert client.request("set_gain", dir="rx", chan=0, db=55.0)["db"] == before
        client.request("set_gain_mode", dir="rx", chan=0, mode="manual")
        assert client.request("set_gain", dir="rx", chan=0, db=55.0)["db"] == 55.0
        assert client.request("get_gain", dir="rx", chan=0)["db"] == 55.0
        # In whole dB, within the table for the frequency.
        for hz, asked, applied in ((900000000, 100, 73), (2400000000, 100, 71),
                                   (5800000000, 100, 62), (5800000000, -20.0, -10),
                                   (5800000000, 55.25, 55), (5800000000, 52.5, 53),
                                   (5800000000, -2.5, -3)):
            client.request("set_frequency", dir="rx", chan=0, hz=hz)
            assert client.request("set_gain", dir="rx", chan=0, db=asked)["db"] == applied


def test_the_transmit_gain_has_steps_of_a_quarter_of_a_decibel(client):
    for asked, applied in ((0.1, 0.0), (0.125, 0.25), (42.6, 42.5), (89.75, 89.75)):
        assert client.request("set_gain", dir="tx", chan=0, db=asked)["db"] == applied


def test_both_channels_of_a_direction_share_an_lo_and_a_filter(client):
    others = {op: client.request(op, dir="tx", chan=1)["hz"]
              for op in ("get_frequency", "get_bandwidth")}
    client.request("set_frequency", dir="rx", chan=0, hz=915000000)
    client.request("set_bandwidth", dir="rx", chan=1, hz=3000000)
    for chan in (0, 1):
        assert client.request("get_frequency", dir="rx", chan=chan)["hz"] == 915000000
        assert client.request("get_bandwidth", dir="rx", chan=chan)["hz"] == 3000000
    assert others == {op: client.request(op, dir="tx", chan=1)["hz"] for op in others}


def test_an_antenna_name_can_have_small_letters(client):
    assert client.request("set_antenna", dir="tx", chan=0, name="a")["name"] == "A"


def test_the_loopback_can_be_set(client):
    for on in (True, False):
        assert client.request("set_loopback", on=on)["on"] is on


def test_the_board_tells_its_limits(client):
    info = client.request("get_info")
    assert info["chip"] == "ad9361"
    assert info["tx_calibrated"] is True
    limits = {name: info[name] for name in info if name.startswith(("min_", "max_"))}
    assert limits == {"min_rate_hz": 520834, "max_rate_hz": 30720000,
                      "min_frequency_hz": 70000000, "max_frequency_hz": 6000000000,
                      "min_bandwidth_hz": 200000, "max_bandwidth_hz": 56000000}


def status_when(client, stream, ready):
    """The first status of the stream that is ready."""
    deadline = time.monotonic() + STATUS_WAIT_S
    while time.monotonic() < deadline:
        for event in client.drain_events(timeout=0.1):
            if event["event"] == "status" and event["stream_id"] == stream and ready(event):
                return event
    pytest.fail("no such status")


def test_the_board_counts_packets_and_not_samples(daemon_with):
    daemon = daemon_with("--rx-packets", "7")
    with control.ControlClient(daemon.addr, daemon.port, client="pytest") as client:
        rx, tx = open_stream(client, "rx"), open_stream(client, "tx")
        for stream in (rx, tx):
            say_hello(client, stream)
            client.request("start_stream", stream_id=stream["stream_id"])
        start = client.request("get_hardware_time")["ticks"] + 1000000
        payload = vita.pack("cs12", [(1, 1)] * 100)
        for n in range(3):
            send(client, tx, vita.build_packet(tx["stream_id"],
                                               vita.PACKET_CLASS_BY_FORMAT["cs12"], n,
                                               start + 100 * n, payload, end_of_burst=n == 2))
        status = status_when(client, rx["stream_id"], lambda status: status["produced"] >= 7)
        assert (status["produced"], status["consumed"]) == (7, 7)
        assert status_when(client, tx["stream_id"],
                           lambda status: status["produced"] >= 3)["produced"] == 3
        # Every run counts from zero.
        client.request("stop_stream", stream_id=tx["stream_id"])
        client.request("start_stream", stream_id=tx["stream_id"])
        client.drain_events(timeout=0.1)
        assert status_when(client, tx["stream_id"], lambda status: True)["produced"] == 0


def test_a_transmit_stream_takes_no_start_time(client):
    stream = open_stream(client, "tx")
    say_hello(client, stream)
    assert refused(client, "start_stream", stream_id=stream["stream_id"],
                   at_ticks=1000) == Status.INVALID_ARGUMENT
    client.request("start_stream", stream_id=stream["stream_id"])
    client.request("stop_stream", stream_id=stream["stream_id"])


def first_ticks(client, at_ticks, *clocks, wanted=None):
    """The time of the first packet of a receive run, and of the board after it.
    Sets the clock to each of ``clocks`` while the start waits. With ``wanted``, takes
    the first packet within that range."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(STATUS_WAIT_S)
        stream = open_stream(client)
        # The packets go to where the hello came from.
        sock.sendto(vita.build_packet(stream["stream_id"], vita.PACKET_CLASS_BY_FORMAT["cs12"],
                                      0, 0, b""), (client.addr, stream["data_port"]))
        client.request("start_stream", stream_id=stream["stream_id"], at_ticks=at_ticks)
        for ticks in clocks:
            client.request("set_hardware_time", ticks=ticks)
        deadline = time.monotonic() + STATUS_WAIT_S
        first = vita.parse_packet(sock.recv(MTU))["ticks"]
        while wanted is not None and first not in wanted:
            assert time.monotonic() < deadline, "no packet in time, the last at %d" % first
            first = vita.parse_packet(sock.recv(MTU))["ticks"]
        now = client.request("get_hardware_time")["ticks"]
        client.request("stop_stream", stream_id=stream["stream_id"])
        client.request("close_stream", stream_id=stream["stream_id"])
    return first, now


def test_a_receive_stream_whose_start_has_passed_starts_at_once(client):
    before = client.request("get_hardware_time")["ticks"]
    first, now = first_ticks(client, before // 2)
    assert before <= first <= now


def test_a_receive_start_ahead_begins_on_its_tick(client):
    tenth = client.request("get_sample_rate")["tick_rate_hz"] // 10
    start = client.request("get_hardware_time")["ticks"] + tenth
    assert first_ticks(client, start)[0] == start
    # A clock set to a time before the start leaves the start where it is.
    start = 11 * tenth
    client.request("set_hardware_time", ticks=8 * tenth)
    assert first_ticks(client, start, 10 * tenth)[0] == start


@pytest.mark.parametrize("seconds", [(100,), (100, 50), (100, 200)],
                         ids=["once", "and_back", "and_on"])
def test_a_receive_start_that_a_new_clock_has_passed_begins_at_once(client, seconds):
    second = client.request("get_sample_rate")["tick_rate_hz"]
    start = client.request("get_hardware_time")["ticks"] + 5 * second
    clocks = [start + ahead * second for ahead in seconds]
    # Packets can be on their way already when the last clock is set.
    wanted = range(clocks[-1], clocks[-1] + 3 * second)
    first, now = first_ticks(client, start, *clocks, wanted=wanted)
    assert first <= now


def test_a_request_for_a_stream_does_not_take_control(client, daemon):
    stream = open_stream(client)
    with control.ControlClient(daemon.addr, daemon.port, client="second") as second:
        for op in ("start_stream", "stop_stream", "close_stream"):
            assert refused(second, op, stream_id=stream["stream_id"]) == Status.NOT_FOUND
        say_hello(client, stream)
        client.request("start_stream", stream_id=stream["stream_id"])
        assert refused(second, "stop_stream",
                       stream_id=stream["stream_id"]) == Status.FAILED_PRECONDITION
        client.request("stop_stream", stream_id=stream["stream_id"])


def test_a_replaced_rate_counts_again_when_it_fits(client):
    client.request("set_sample_rate", dir="tx", hz=4000000)
    for hz, tx_hz in ((30720000, 30720000), (2000000, 4000000)):
        rates = client.request("set_sample_rate", dir="rx", hz=hz)
        assert (rates["rx_hz"], rates["tx_hz"]) == (hz, tx_hz)
    open_stream(client, "tx")


def test_a_session_does_not_know_the_rates_that_another_one_asked_for(daemon_with):
    daemon = daemon_with()
    with control.ControlClient(daemon.addr, daemon.port, client="first") as client:
        client.request("set_sample_rate", dir="tx", hz=4000000)
        rates = client.request("set_sample_rate", dir="rx", hz=2000000)
        assert (rates["rx_hz"], rates["tx_hz"]) == (2000000, 4000000)
        # These two have no common radio rate, so one replaces the other.
        client.request("set_sample_rate", dir="rx", hz=30720000)
        with pytest.raises(control.ControlError, match="was replaced") as error:
            open_stream(client, "tx")
        assert error.value.code == Status.FAILED_PRECONDITION
    with control.ControlClient(daemon.addr, daemon.port, client="second") as client:
        # Nor does it need rates of its own for a stream.
        opened = open_stream(client, "tx")
        client.request("close_stream", stream_id=opened["stream_id"])
        rates = client.request("set_sample_rate", dir="rx", hz=2000000)
        assert (rates["rx_hz"], rates["tx_hz"]) == (2000000, 2000000)
        open_stream(client, "tx")
