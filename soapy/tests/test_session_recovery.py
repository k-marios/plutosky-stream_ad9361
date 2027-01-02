"""Control-session recovery: a lost session is reported and re-established.

Runs the module through the SoapySDR Python bindings against
tools/fake_daemon.py. Start pytest from the clone root with
SOAPY_SDR_PLUGIN_PATH pointing at the build, for example:

    SOAPY_SDR_PLUGIN_PATH=$PWD/soapy/build python -m pytest \\
        soapy/tests/test_session_recovery.py -q
"""

import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
FAKE_DAEMON = TOOLS / "fake_daemon.py"
LISTENING_LINE = re.compile(r"fake_daemon listening on (?P<addr>\S+):(?P<port>\d+)")
START_TIMEOUT_S = 15.0
STOP_TIMEOUT_S = 5.0
SESSION_LOSS_TIMEOUT_S = 5.0
# The module asks for a sign of life 4 to 8 s after the last one and waits 8 s
# for it. The rest is time to spare.
SILENT_BOARD_TIMEOUT_S = 20.0

os.environ.setdefault("SOAPY_SDR_PLUGIN_PATH", str(ROOT / "soapy" / "build"))
os.environ.setdefault("SOAPY_SDR_ROOT", str(ROOT / "soapy" / "build"))


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakeDaemon:
    def __init__(self, port, log_path, *extra_args):
        self.port = port
        self.log_path = log_path
        self.log = open(log_path, "w")
        self.process = subprocess.Popen(
            [sys.executable, str(FAKE_DAEMON), "--control-port", str(port),
             "--discovery-port", "0", "--verbose"] + list(extra_args),
            cwd=str(ROOT), stdout=self.log, stderr=subprocess.STDOUT)
        self._wait_listening()

    def _wait_listening(self):
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                with open(self.log_path) as handle:
                    pytest.fail("fake daemon exited early:\n" + handle.read())
            with open(self.log_path) as handle:
                if LISTENING_LINE.search(handle.read()):
                    return
            time.sleep(0.05)
        self.stop()
        pytest.fail("fake daemon did not report a listening port")

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.log.close()

    def text(self):
        with open(self.log_path) as handle:
            return handle.read()


@pytest.fixture
def daemon(tmp_path):
    port = free_port()
    running = FakeDaemon(port, str(tmp_path / "fake_daemon.log"))
    yield running
    running.stop()


def test_a_lost_session_is_reported_and_replaced(daemon):
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    rx = tx = None
    try:
        # The first mutating call opens the control session.
        device.setGain(soapy.SOAPY_SDR_RX, 0, 30)
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        tx = device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        device.activateStream(tx)

        # Ending the daemon ends the Session stream and releases its streams.
        daemon.stop()
        deadline = time.monotonic() + SESSION_LOSS_TIMEOUT_S
        statuses = []
        while time.monotonic() < deadline:
            result = device.readStreamStatus(tx, timeoutUs=100000)
            statuses.append(result.ret)
            if result.ret == soapy.SOAPY_SDR_STREAM_ERROR:
                break
        else:
            pytest.fail(f"no stream error after session loss: {statuses}")

        # Both receive and transmit calls fail loudly instead of using the dead
        # session, and the receive status reports the error as well.
        rx_status = device.readStreamStatus(rx, timeoutUs=0)
        assert rx_status.ret == soapy.SOAPY_SDR_STREAM_ERROR
        chunk = np.zeros(64, dtype=np.complex64)
        failed_write = device.writeStream(tx, [chunk], len(chunk), 0, 0, 100000)
        assert failed_write.ret == soapy.SOAPY_SDR_STREAM_ERROR
        read_buffer = np.zeros(64, dtype=np.complex64)
        failed_read = device.readStream(rx, [read_buffer], len(read_buffer), timeoutUs=0)
        assert failed_read.ret == soapy.SOAPY_SDR_STREAM_ERROR

        # A restarted daemon is reached by the next mutating call, which opens
        # a new session. The old stream handles stay dead.
        restarted = FakeDaemon(daemon.port, daemon.log_path + ".restarted")
        try:
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    # A daemon starts with automatic gain, which would ignore the gain.
                    device.setGainMode(soapy.SOAPY_SDR_RX, 0, False)
                    device.setGain(soapy.SOAPY_SDR_RX, 0, 23)
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.2)
            assert device.getGain(soapy.SOAPY_SDR_RX, 0) == 23
            assert "session" in restarted.text()

            still_dead = device.writeStream(tx, [chunk], len(chunk), 0, 0, 100000)
            assert still_dead.ret == soapy.SOAPY_SDR_STREAM_ERROR

            # No stream transmits, so the board does not get the gain yet.
            device.setGain(soapy.SOAPY_SDR_TX, 0, 40)
            assert device.getGain(soapy.SOAPY_SDR_TX, 0) == 0

            # The new session can open a new stream.
            fresh = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
            device.closeStream(fresh)
        finally:
            restarted.stop()

        # Closing a stream whose session died must not try to close it on the
        # dead daemon or wait for a burst that will never be acknowledged.
        device.closeStream(rx)
        rx = None
        device.closeStream(tx)
        tx = None
    finally:
        if rx is not None:
            device.closeStream(rx)
        if tx is not None:
            device.closeStream(tx)
        del device


def test_a_restarted_board_starts_a_new_clock_estimate(daemon):
    # The board's clock starts from zero. Taking it to run on from the old time
    # makes a queued burst look played, so that deactivating cuts it off.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    streams = [device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])]
    device.setHardwareTime(100 * 1000000000)
    device.activateStream(streams[0])
    time.sleep(0.1)
    daemon.stop()
    deadline = time.monotonic() + SESSION_LOSS_TIMEOUT_S
    while device.readStreamStatus(streams[0], timeoutUs=100000).ret != soapy.SOAPY_SDR_STREAM_ERROR:
        assert time.monotonic() < deadline, "no stream error after session loss"
    device.closeStream(streams.pop())

    restarted = FakeDaemon(daemon.port, daemon.log_path + ".restarted")
    try:
        deadline = time.monotonic() + 10.0
        while not streams:
            try:
                streams.append(device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0]))
            except RuntimeError:
                assert time.monotonic() < deadline
                time.sleep(0.2)
        device.activateStream(streams[0])
        time.sleep(0.05)
        start = device.getHardwareTime() + 200000000
        chunk = np.zeros(1000, dtype=np.complex64)
        assert device.writeStream(streams[0], [chunk], len(chunk), soapy.SOAPY_SDR_HAS_TIME, start,
                                  100000).ret == len(chunk)
        device.deactivateStream(streams[0])
        ack = device.readStreamStatus(streams[0], timeoutUs=2000000)
        assert ack.ret == 0 and ack.flags & soapy.SOAPY_SDR_END_BURST
        assert ack.timeNs > start
        device.closeStream(streams.pop())
    finally:
        restarted.stop()
        while streams:
            device.closeStream(streams.pop())
        del device


def test_a_receive_stream_recovers_from_a_lost_stop_reply(tmp_path):
    # The daemon refuses to stop the stream again, because it has stopped.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"),
                        "--lose-reply", "stop_stream")
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        chunk = np.zeros(1000, dtype=np.complex64)
        assert device.deactivateStream(rx) == soapy.SOAPY_SDR_STREAM_ERROR
        # The stream is deactivated all the same, with nothing left to read.
        assert device.readStream(rx, [chunk], len(chunk), timeoutUs=50000).ret \
            == soapy.SOAPY_SDR_TIMEOUT
        device.activateStream(rx)
        assert device.readStream(rx, [chunk], len(chunk), timeoutUs=1000000).ret > 0
        device.closeStream(rx)
        del device
    finally:
        daemon.stop()


@pytest.mark.parametrize("order", [("tx", "rx"), ("rx", "tx")], ids=["tx_first", "rx_first"])
def test_streams_are_replaced_one_at_a_time_after_a_restart(daemon, order):
    # The restarted daemon gives out the same stream ids again. The first new
    # stream must not take the place of an old one that is still open.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    directions = {"rx": soapy.SOAPY_SDR_RX, "tx": soapy.SOAPY_SDR_TX}
    chunk = np.zeros(64, dtype=np.complex64)

    def works(name, stream):
        if name == "tx":
            return device.writeStream(stream, [chunk], len(chunk), 0, 0, 1000000).ret == len(chunk)
        return device.readStream(stream, [chunk], len(chunk), timeoutUs=1000000).ret == len(chunk)

    streams = {}
    for name in order:
        streams[name] = device.setupStream(directions[name], soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(streams[name])
    daemon.stop()
    deadline = time.monotonic() + SESSION_LOSS_TIMEOUT_S
    while device.readStreamStatus(streams["tx"], timeoutUs=100000).ret != \
            soapy.SOAPY_SDR_STREAM_ERROR:
        assert time.monotonic() < deadline, "no stream error after session loss"

    restarted = FakeDaemon(daemon.port, daemon.log_path + ".restarted")
    try:
        # The other way round, so that each new stream has the id of the old
        # stream of the other direction.
        for name in reversed(order):
            device.closeStream(streams.pop(name))
            deadline = time.monotonic() + 10.0
            while name not in streams:
                try:
                    streams[name] = device.setupStream(directions[name], soapy.SOAPY_SDR_CF32, [0])
                except RuntimeError:
                    assert time.monotonic() < deadline
                    time.sleep(0.2)
            device.activateStream(streams[name])
            assert works(name, streams[name])
        for name in order:
            assert works(name, streams[name])
        while streams:
            device.closeStream(streams.popitem()[1])
        assert restarted.text().count("close_stream") == 2
        del device
    finally:
        restarted.stop()


def test_a_stream_replaced_before_it_is_closed_keeps_working(daemon):
    # Old and new streams have the same ids. Closing the old ones must not take
    # samples and reports from the new ones.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")

    def open_streams():
        streams = [device.setupStream(direction, soapy.SOAPY_SDR_CF32, [0])
                   for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX)]
        for stream in streams:
            device.activateStream(stream)
        return streams

    old = open_streams()
    daemon.stop()
    deadline = time.monotonic() + SESSION_LOSS_TIMEOUT_S
    while device.readStreamStatus(old[1], timeoutUs=100000).ret != soapy.SOAPY_SDR_STREAM_ERROR:
        assert time.monotonic() < deadline, "no stream error after session loss"
    restarted = FakeDaemon(daemon.port, daemon.log_path + ".restarted")
    try:
        new = None
        deadline = time.monotonic() + 10.0
        while new is None:
            try:
                new = open_streams()
            except RuntimeError:
                assert time.monotonic() < deadline
                time.sleep(0.2)
        chunk = np.zeros(1000, dtype=np.complex64)

        def works():
            flags = soapy.SOAPY_SDR_END_BURST | soapy.SOAPY_SDR_HAS_TIME
            ahead = device.getHardwareTime() + 200000000
            assert device.writeStream(new[1], [chunk], 1000, flags, ahead, 1000000).ret == 1000
            status = device.readStreamStatus(new[1], timeoutUs=1000000)
            assert status.ret == 0 and status.flags & soapy.SOAPY_SDR_END_BURST
            # More than the queue can hold from before.
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                assert device.readStream(new[0], [chunk], 1000, timeoutUs=1000000).ret > 0

        works()
        for stream in old:
            device.closeStream(stream)
        works()
        for stream in new:
            device.closeStream(stream)
        del device
    finally:
        restarted.stop()


def test_a_stream_that_stops_just_after_a_restart_says_so(daemon):
    # The clock of the restarted board begins again far behind the old one.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    device.setHardwareTime(100 * 1000000000)
    chunk = np.zeros(1000, dtype=np.complex64)
    rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
    device.activateStream(rx)
    assert device.readStream(rx, [chunk], 1000, timeoutUs=1000000).ret > 0

    def read_until_error():
        deadline = time.monotonic() + 3.0
        while device.readStream(rx, [chunk], 1000, timeoutUs=100000).ret != \
                soapy.SOAPY_SDR_STREAM_ERROR:
            assert time.monotonic() < deadline, "no stream error"

    daemon.stop()
    read_until_error()
    device.closeStream(rx)
    restarted = FakeDaemon(daemon.port, daemon.log_path + ".restarted", "--fail-after", "500")
    try:
        rx = None
        deadline = time.monotonic() + 10.0
        while rx is None:
            try:
                rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
            except RuntimeError:
                assert time.monotonic() < deadline
                time.sleep(0.2)
        device.activateStream(rx)
        read_until_error()
        device.closeStream(rx)
        del device
    finally:
        restarted.stop()


def test_a_board_that_goes_silent_ends_the_streams(daemon):
    # A board without power leaves the control connection open. Nothing arrives
    # any more, and nothing is refused either.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
    tx = device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])
    device.activateStream(rx)
    device.activateStream(tx)
    chunk = np.zeros(1000, dtype=np.complex64)
    assert device.readStream(rx, [chunk], len(chunk), timeoutUs=1000000).ret > 0
    daemon.process.send_signal(signal.SIGSTOP)
    try:
        started = time.monotonic()
        ret = 0
        while ret != soapy.SOAPY_SDR_STREAM_ERROR:
            assert time.monotonic() - started < SILENT_BOARD_TIMEOUT_S, "still waiting"
            ret = device.readStream(rx, [chunk], len(chunk), timeoutUs=200000).ret
        assert device.writeStream(tx, [chunk], len(chunk), 0, 0, 100000).ret \
            == soapy.SOAPY_SDR_STREAM_ERROR
        # Neither call fails or waits for an answer.
        closing = time.monotonic()
        for stream in (rx, tx):
            device.deactivateStream(stream)
            device.closeStream(stream)
        assert time.monotonic() - closing < 1.0
        del device
    finally:
        daemon.process.send_signal(signal.SIGCONT)


@pytest.mark.parametrize("first", ["rx", "tx"])
def test_a_stream_closed_while_the_session_is_lost_opens_no_other(daemon, first):
    # The module logs the loss before it tells the streams. The log handler holds it
    # there until they are closed.
    soapy = pytest.importorskip("SoapySDR")
    messages, lost, closed = [], threading.Event(), threading.Event()

    def handler(_, message):
        messages.append(message)
        if "control session lost" in message:
            lost.set()
            closed.wait(5.0)

    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    streams = {"rx": device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0]),
               "tx": device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])}
    for stream in streams.values():
        device.activateStream(stream)
    soapy.registerLogHandler(handler)
    try:
        daemon.process.kill()
        assert lost.wait(10.0)
        for name in sorted(streams, key=lambda name: name != first):
            assert device.deactivateStream(streams[name]) == 0
            device.closeStream(streams[name])
    finally:
        closed.set()
        del device
        soapy.registerLogHandler(None)
    assert not [message for message in messages if "failed" in message]


@pytest.mark.parametrize("during,request_name", [
    ("activate", "get_hardware_time"), ("activate", "set_gain"),
    ("deactivate", "set_gain"), ("park", "set_gain")])
def test_a_session_lost_during_a_request_opens_no_other(tmp_path, during, request_name):
    # A stream needs several requests to start or stop. The board dies during one of
    # them, and the others must not open a session for a stream that is gone.
    soapy = pytest.importorskip("SoapySDR")
    messages, lost = [], threading.Event()

    def handler(_, message):
        messages.append(message)
        if "control session lost" in message:
            lost.set()

    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"),
                        "--delay", f"{request_name}:1000")
    waiting = "holding a request\n"

    def kill_during_the_next(seen):
        deadline = time.monotonic() + 10.0
        while daemon.text().count(waiting) == seen and time.monotonic() < deadline:
            time.sleep(0.01)
        daemon.process.kill()

    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        tx = device.setupStream(soapy.SOAPY_SDR_TX, soapy.SOAPY_SDR_CF32, [0])
        if during != "activate":
            device.activateStream(tx)
        killer = threading.Thread(target=kill_during_the_next,
                                  args=(daemon.text().count(waiting),))
        soapy.registerLogHandler(handler)
        try:
            killer.start()
            if during == "activate":
                with pytest.raises(RuntimeError, match="session was lost"):
                    device.activateStream(tx)
            else:
                # An ended burst keeps the stream running for a while.
                flags = soapy.SOAPY_SDR_END_BURST if during == "park" else 0
                np = pytest.importorskip("numpy")
                chunk = np.zeros(1000, dtype=np.complex64)
                assert device.writeStream(tx, [chunk], len(chunk), flags).ret == len(chunk)
                assert device.deactivateStream(tx) == 0
            assert lost.wait(10.0)
            device.closeStream(tx)
        finally:
            killer.join()
            del device
            soapy.registerLogHandler(None)
    finally:
        daemon.stop()
    assert not [message for message in messages
                if "control session:" in message or "stream" in message and "failed" in message]


def test_an_idle_session_stays_open(daemon):
    # The module asks for a sign of life every 4 s, also when nothing else is
    # sent. A server that takes this for abuse ends the connection at the third.
    soapy = pytest.importorskip("SoapySDR")
    device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
    device.setGain(soapy.SOAPY_SDR_RX, 0, 30)
    time.sleep(20.0)
    device.setGain(soapy.SOAPY_SDR_RX, 0, 31)
    assert daemon.text().count(" opened by ") == 1
    del device


def test_streams_close_when_the_daemon_refuses_to_stop_them(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    daemon = FakeDaemon(free_port(), str(tmp_path / "fake_daemon.log"),
                        "--refuse", "stop_stream:1", "--refuse", "stop_stream:2")
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
            stream = device.setupStream(direction, soapy.SOAPY_SDR_CF32, [0])
            device.activateStream(stream)
            device.closeStream(stream)
        assert daemon.text().count("close_stream") == 2
        # A receive stream that still counted as active would slow transmit down.
        device.setSampleRate(soapy.SOAPY_SDR_RX, 0, 2e6)
        del device
    finally:
        daemon.stop()


def _start_hanging_session_server(port):
    grpc = pytest.importorskip("grpc")
    import concurrent.futures

    sys.path.insert(0, str(TOOLS))
    import control

    serialize = lambda message: message.SerializeToString()

    def board_info():
        return control.from_dict("BoardInfo", {
            "serial": "HANG0001",
            "version": "test",
            "chip": "ad9361",
            "channels": 1,
            "min_rate_hz": 520833,
            "max_rate_hz": 61440000,
            "min_frequency_hz": 70000000,
            "max_frequency_hz": 6000000000,
            "min_bandwidth_hz": 200000,
            "max_bandwidth_hz": 20000000,
            "tx_calibrated": True,
            "formats": ["CS12", "CS8", "BFP8"],
            "mtus": [1500],
        })

    def sample_rate():
        return control.from_dict("SampleRateReply", {
            "hz": 4915200,
            "rx_hz": 4915200,
            "tx_hz": 4915200,
            "tick_rate_hz": 4915200,
            "rx_ticks_per_sample": 1,
            "tx_ticks_per_sample": 1,
            "rx_delay_ticks": 0,
            "tx_delay_ticks": 0,
        })

    def session(commands, context):
        next(commands, None)
        # Accept the Session call but never answer SessionOpened; the client
        # deadline has to end the call.
        while context.is_active():
            time.sleep(0.05)
        if False:
            yield None

    handlers = {
        control.method("Session"): grpc.stream_stream_rpc_method_handler(
            session,
            request_deserializer=control.MESSAGES["SessionCommand"].FromString,
            response_serializer=serialize),
    }
    for op, reply in (("get_info", board_info), ("get_sample_rate", sample_rate)):
        rpc, request_name, _, _ = control.RPCS[op]
        handlers[control.method(rpc)] = grpc.unary_unary_rpc_method_handler(
            lambda request, context, reply=reply: reply(),
            request_deserializer=control.MESSAGES[request_name].FromString,
            response_serializer=serialize)

    class Handler(grpc.GenericRpcHandler):
        def service(self, details):
            return handlers.get(details.method)

    server = grpc.server(concurrent.futures.ThreadPoolExecutor(max_workers=8))
    server.add_generic_rpc_handlers((Handler(),))
    assert server.add_insecure_port("127.0.0.1:%d" % port) == port
    server.start()
    return server


def test_session_setup_times_out_and_is_reported():
    soapy = pytest.importorskip("SoapySDR")
    port = free_port()
    server = _start_hanging_session_server(port)
    try:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        started = time.monotonic()
        with pytest.raises(RuntimeError) as error:
            device.setGain(soapy.SOAPY_SDR_RX, 0, 30)
        elapsed = time.monotonic() - started
        assert "control session" in str(error.value)
        assert "no answer in time" in str(error.value)
        assert 3.0 < elapsed < 8.0, elapsed
        del device
    finally:
        server.stop(0).wait()
