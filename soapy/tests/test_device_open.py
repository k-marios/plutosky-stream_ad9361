"""Opening a device: which board a serial number names, a board that has no valid
sample rate, and what a device lists and refuses once it is open.

Runs the module through the SoapySDR Python bindings against
tools/fake_daemon.py, like test_session_recovery.py.
"""

import contextlib
import ctypes
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import threading

import pytest

from test_session_recovery import TOOLS, FakeDaemon, free_port

RATE_HZ = 2e6
RUN_TIMEOUT_S = 30.0


@contextlib.contextmanager
def fake_daemon(tmp_path, *args):
    port = free_port()
    running = FakeDaemon(port, str(tmp_path / ("fake_daemon_%d.log" % port)), *args)
    try:
        yield running
    finally:
        running.stop()


def test_a_serial_picks_the_board_at_an_address(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path, "--serial", "BOARD_A") as daemon:
        args = f"driver=plutosky,addr=127.0.0.1,port={daemon.port}"
        assert len(soapy.Device.enumerate(args)) == 1
        # UHD applications see another serial, which names the same board.
        alias = soapy.Device.enumerate(args + ",type=soapy")[0]["serial"]
        assert alias != "BOARD_A"
        for serial in ("BOARD_A", alias, ""):
            assert len(soapy.Device.enumerate(args + ",serial=" + serial)) == 1
            device = soapy.Device(args + ",serial=" + serial)
            assert device.getHardwareInfo()["serial"] == "BOARD_A"
            del device
        assert len(soapy.Device.enumerate(args + ",serial=BOARD_B")) == 0
        with pytest.raises(RuntimeError) as error:
            soapy.Device(args + ",serial=BOARD_B")
        assert "BOARD_A" in str(error.value) and "BOARD_B" in str(error.value)


@contextlib.contextmanager
def discovery(boards):
    """Answers one discovery port for several boards, each from its address."""
    pytest.importorskip("grpc")
    sys.path.insert(0, str(TOOLS))
    import control

    sockets = {}
    with contextlib.ExitStack() as stack:
        for addr in boards:
            sockets[addr] = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            try:
                sockets[addr].bind((addr, 0))
            except OSError:
                pytest.skip("this host has no address " + addr)
        listener = sockets["127.0.0.1"]
        stop = threading.Event()
        listener.settimeout(0.1)

        def answer():
            while not stop.is_set():
                try:
                    _, peer = listener.recvfrom(1024)
                except socket.timeout:
                    continue
                for addr, (serial, port) in boards.items():
                    reply = control.from_dict("DiscoveryReply", {
                        "name": "plutosky-stream", "serial": serial, "version": "fake",
                        "control_port": port, "mac": "02:00:00:00:00:01"})
                    sockets[addr].sendto(reply.SerializeToString(), peer)

        thread = threading.Thread(target=answer)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            stop.set()
            thread.join()


def test_a_serial_picks_the_board_among_those_discovered(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path, "--serial", "BOARD_A") as first, \
            fake_daemon(tmp_path, "--serial", "BOARD_B", "--bind", "127.0.0.2") as second, \
            discovery({"127.0.0.1": ("BOARD_A", first.port),
                       "127.0.0.2": ("BOARD_B", second.port)}) as port:
        args = f"driver=plutosky,discovery_port={port}"
        assert len(soapy.Device.enumerate(args)) == 2
        for serial in ("BOARD_A", "BOARD_B"):
            found = soapy.Device.enumerate(args + ",serial=" + serial)
            assert [board["serial"] for board in found] == [serial]
            # A program shows the same name for a board that it was given the address of.
            by_address = soapy.Device.enumerate(
                "driver=plutosky,addr=%(addr)s,port=%(port)s" % found[0])
            assert [board["label"] for board in by_address] == [found[0]["label"]]
            assert found[0]["label"] == "PlutoSky %s %s" % (serial, found[0]["addr"])
            device = soapy.Device(args + ",serial=" + serial)
            assert device.getHardwareInfo()["serial"] == serial
            del device
        with pytest.raises(RuntimeError) as error:
            soapy.Device(args + ",serial=BOARD_C")
        assert "no board with serial BOARD_C" in str(error.value)


def refusals(*numbers):
    return [arg for n in numbers for arg in ("--refuse", "get_sample_rate:%d" % n)]


def test_a_board_without_a_valid_rate_opens_and_takes_a_new_one(tmp_path):
    # After a sample-rate change that failed, the daemon answers no question
    # about the rate until one is set.
    soapy = pytest.importorskip("SoapySDR")
    np = pytest.importorskip("numpy")
    with fake_daemon(tmp_path, *refusals(1)) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        device.setSampleRate(soapy.SOAPY_SDR_RX, 0, RATE_HZ)
        assert device.getSampleRate(soapy.SOAPY_SDR_RX, 0) == RATE_HZ
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        device.activateStream(rx)
        chunk = np.zeros(1000, dtype=np.complex64)
        assert device.readStream(rx, [chunk], len(chunk), timeoutUs=1000000).ret > 0
        device.closeStream(rx)
        del device


def test_a_board_without_a_valid_rate_refuses_what_needs_one(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path, *refusals(1, 2, 3, 4, 5)) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        with pytest.raises(RuntimeError):
            device.getSampleRate(soapy.SOAPY_SDR_RX, 0)
        with pytest.raises(RuntimeError):
            device.getHardwareTime()
        with pytest.raises(RuntimeError):
            device.setHardwareTime(1000000000)
        rx = device.setupStream(soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_CF32, [0])
        with pytest.raises(RuntimeError):
            device.activateStream(rx)
        # The status reports of an open stream need no rate either.
        assert device.readStreamStatus(rx, timeoutUs=200000).ret == soapy.SOAPY_SDR_TIMEOUT
        device.closeStream(rx)
        assert device.getHardwareTime() >= 0
        del device


@pytest.mark.parametrize("channels", [0, 3])
def test_a_board_with_an_impossible_channel_count_is_refused(tmp_path, channels):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path, "--channels", str(channels)) as daemon:
        with pytest.raises(RuntimeError, match="reports %d channels" % channels):
            soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")


def test_each_direction_lists_the_sensors_it_has(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        assert list(device.listSensors(soapy.SOAPY_SDR_RX, 0)) == ["rssi", "lo_locked"]
        assert list(device.listSensors(soapy.SOAPY_SDR_TX, 0)) == ["lo_locked"]
        assert device.readSensor(soapy.SOAPY_SDR_TX, 0, "lo_locked") == "true"
        del device


def stream_defaults(device, direction):
    return {info.key: info.value for info in device.getStreamArgsInfo(direction, 0)}


def native_format(soapy, device, direction):
    # The Python call for this can't be used in SoapySDR 0.8, so this asks the C
    # interface of the library that the bindings have loaded.
    ask = ctypes.CDLL(soapy._SoapySDR.__file__).SoapySDRDevice_getNativeStreamFormat
    ask.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double)]
    ask.restype = ctypes.c_char_p
    full_scale = ctypes.c_double()
    name = ask(int(device.this), direction, 0, ctypes.byref(full_scale))
    return name.decode(), full_scale.value


@pytest.mark.parametrize("wire,scale,native,full_scale,samples", [
    ("cs12", 16, "CS12", 2047, 481), ("cs8", 12, "CS8", 127, 722),
    ("bfp8", 12, "CS16", 2047, 688), ("bfp8", 16, "CS16", 32752, 688)])
def test_device_arguments_are_the_defaults_of_the_streams(tmp_path, wire, scale, native,
                                                          full_scale, samples):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port},"
                              f"wire={wire},cs16_scale={scale},mtu=1500,rx_queue=77")
        for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
            defaults = stream_defaults(device, direction)
            assert (defaults["wire"], defaults["mtu"], defaults["rx_queue"]) == (wire, "1500", "77")
            # A client that takes the native format has to get one that goes with
            # the wire format. SoapyRemote would spoil CS8 when it transmits.
            offered = native_format(soapy, device, direction)
            if wire == "cs8" and direction == soapy.SOAPY_SDR_TX:
                assert offered == ("CS16", 2047)
            else:
                assert offered == (native, full_scale)
            for stream_format in (offered[0], soapy.SOAPY_SDR_CF32):
                stream = device.setupStream(direction, stream_format, [0])
                assert device.getStreamMTU(stream) == samples
                device.closeStream(stream)
        del device


def test_a_stream_argument_wins_over_the_device_argument(tmp_path):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port},wire=bfp8")

        def samples(direction, args):
            stream = device.setupStream(direction, soapy.SOAPY_SDR_CF32, [0], args)
            try:
                return device.getStreamMTU(stream)
            finally:
                device.closeStream(stream)

        for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
            assert samples(direction, {"wire": "cs12"}) == 481
            assert samples(direction, {}) == 688
            # UHD's own default names no wire format, its other names do.
            assert samples(direction, {"WIRE": "sc16"}) == 688
            assert samples(direction, {"WIRE": "sc12"}) == 481
            device.writeSetting(direction, 0, "wire", "cs8")
            assert samples(direction, {}) == 722
            assert samples(direction, {"wire": "cs12"}) == 481
        del device


def test_a_device_opened_from_a_search_result_keeps_the_stream_defaults(tmp_path):
    # UHD programs open a device this way.
    soapy = pytest.importorskip("SoapySDR")
    given = {"wire": "bfp8", "mtu": "1500", "rx_queue": "77", "cs16_scale": "16",
             "duplex_tx_rate_limit_sps": "8000000", "tx_only_rate_limit_sps": "9000000"}
    with fake_daemon(tmp_path) as daemon:
        found, = soapy.Device.enumerate(dict(given, driver="plutosky", addr="127.0.0.1",
                                             port=str(daemon.port)))
        assert {key: found[key] for key in given} == given
        device = soapy.Device(found)
        defaults = stream_defaults(device, soapy.SOAPY_SDR_RX)
        assert (defaults["wire"], defaults["rx_queue"], defaults["cs16_scale"]) \
            == ("bfp8", "77", "16")
        assert float(defaults["duplex_tx_rate_limit_sps"]) == 8000000
        assert float(defaults["tx_only_rate_limit_sps"]) == 9000000
        del device


@pytest.mark.parametrize("argument,message", [
    ("wire=cs16", "unknown wire format cs16"), ("wire=", "unknown wire format"),
    ("mtu=1400", "unsupported MTU 1400")])
def test_a_wrong_stream_default_does_not_open(tmp_path, argument, message):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path) as daemon:
        with pytest.raises(RuntimeError, match=message):
            soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port},{argument}")


# The control protocol holds a rate in 32 bits. The first value is 2 MHz there.
@pytest.mark.parametrize("hz", [2 ** 32 + 2000000, 1e300, -2000000, float("nan")])
def test_a_rate_that_does_not_fit_is_refused(tmp_path, hz):
    soapy = pytest.importorskip("SoapySDR")
    with fake_daemon(tmp_path) as daemon:
        device = soapy.Device(f"driver=plutosky,addr=127.0.0.1,port={daemon.port}")
        for direction in (soapy.SOAPY_SDR_RX, soapy.SOAPY_SDR_TX):
            device.setSampleRate(direction, 0, RATE_HZ)
            device.setBandwidth(direction, 0, RATE_HZ)
            with pytest.raises(ValueError, match="sample rate"):
                device.setSampleRate(direction, 0, hz)
            with pytest.raises(ValueError, match="bandwidth"):
                device.setBandwidth(direction, 0, hz)
            assert device.getSampleRate(direction, 0) == RATE_HZ
            assert device.getBandwidth(direction, 0) == RATE_HZ
        del device


def test_a_second_copy_of_the_module_does_no_harm(tmp_path):
    # An installed copy is loaded next to a build tree.
    pytest.importorskip("SoapySDR")
    built = pathlib.Path(os.environ["SOAPY_SDR_PLUGIN_PATH"].split(os.pathsep)[0]) / "libplutosky.so"
    if not built.is_file():
        pytest.skip("the module is not in the first folder of SOAPY_SDR_PLUGIN_PATH")
    folders = [tmp_path / name for name in ("installed", "build")]
    for folder in folders:
        folder.mkdir()
        shutil.copy(built, folder)
    env = dict(os.environ, SOAPY_SDR_ROOT=str(tmp_path),
               SOAPY_SDR_PLUGIN_PATH=os.pathsep.join(str(folder) for folder in folders))
    program = ("import SoapySDR, sys\n"
               "device = SoapySDR.Device(sys.argv[1])\n"
               "print(device.getHardwareKey(), len(SoapySDR.listModules()))\n")
    with fake_daemon(tmp_path) as daemon:
        completed = subprocess.run(
            [sys.executable, "-c", program, f"driver=plutosky,addr=127.0.0.1,port={daemon.port}"],
            env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT_S)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.split()[-2:] == ["FAKE0001", "2"]
