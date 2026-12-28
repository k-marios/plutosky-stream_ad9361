"""The tools end with a short message, not with a traceback, when something is wrong that
the user can put right."""

import os
import signal
import socket
import struct
import subprocess
import sys

import pytest

import vrt_dump

TOOLS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# An address for documentation, which no computer has.
FOREIGN_ADDRESS = "192.0.2.1"


def run_tool(name, *args, **options):
    return subprocess.run([sys.executable, os.path.join(TOOLS, name), *args],
                          capture_output=True, text=True, timeout=60, **options)


def refusal(name, *args, **options):
    """The message of a tool that is expected to give up."""
    done = run_tool(name, *args, **options)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "Traceback" not in done.stderr
    last = done.stderr.splitlines()[-1]
    assert last.startswith(name + ": error: "), done.stderr
    return last


@pytest.fixture
def unused_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


def test_vrt_bench_without_a_board(unused_port):
    message = refusal("vrt_bench.py", "--port", str(unused_port))
    assert "cannot reach the board at 127.0.0.1:%d: " % unused_port in message


@pytest.mark.parametrize("rate", ["-5", "1e12", "nan", "inf", "fast"])
def test_vrt_bench_with_an_impossible_rate(rate):
    assert "invalid rate value: '%s'" % rate in refusal("vrt_bench.py", "--rate", rate)


def test_vrt_bench_stopped_while_it_waits_for_the_board():
    with socket.create_server(("127.0.0.1", 0)) as silent:
        silent.settimeout(30)
        bench = subprocess.Popen([sys.executable, os.path.join(TOOLS, "vrt_bench.py"),
                                  "--port", str(silent.getsockname()[1])],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 # A test run in the background can have SIGINT ignored.
                                 preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        try:
            with silent.accept()[0]:
                bench.send_signal(signal.SIGINT)
                out, err = bench.communicate(timeout=30)
        finally:
            bench.kill()
    assert (bench.returncode, out, err) == (130, "", "")


def test_vrt_bench_shows_what_the_board_refuses(daemon):
    message = refusal("vrt_bench.py", "--port", str(daemon.port), "--rate", "1000000",
                      "--channels", "5")
    assert "open_stream" in message


@pytest.mark.parametrize("tool", ["vrt_bench.py", "vrt_dump.py"])
def test_an_address_to_listen_on_that_does_not_work(tool):
    for address in ("nonsense", "127.0.0.1", "127.0.0.1:port", "127.0.0.1:70000"):
        assert "is not of the form ADDRESS:PORT" in refusal(tool, "--listen", address)
    assert ("cannot listen on %s:5000: " % FOREIGN_ADDRESS
            in refusal(tool, "--listen", FOREIGN_ADDRESS + ":5000"))
    assert "'xyz'" in refusal(tool, "--listen", "127.0.0.1:0", "--stream-id", "xyz")


def test_vrt_dump_of_a_file_that_is_no_capture(tmp_path):
    missing = str(tmp_path / "missing.pcap")
    assert refusal("vrt_dump.py", "--pcap", missing).endswith(
        missing + ": No such file or directory")
    header = struct.pack("<IHHiIII", vrt_dump.PCAP_MAGIC_LE, 2, 4, 0, 0, 65535, 1)
    section = struct.pack("<IIIHHqI", vrt_dump.PCAPNG_BLOCK_SECTION_HEADER, 28,
                          vrt_dump.PCAPNG_BYTE_ORDER_MAGIC, 1, 0, -1, 28)
    interface = struct.pack("<III", vrt_dump.PCAPNG_BLOCK_INTERFACE_DESCRIPTION, 12, 12)
    # A block that the tool passes over, by a length that leads nowhere.
    no_length = section + struct.pack("<II", 5, 0)
    for blob, message in ((b"", "not a pcap or pcapng file"),
                          (b"no capture", "not a pcap or pcapng file"),
                          (header[:10], "the capture is damaged"),
                          (section[:20], "the capture is damaged"),
                          (no_length + bytes(20), "the capture is damaged"),
                          (section + interface, "the capture is damaged")):
        path = tmp_path / "file"
        path.write_bytes(blob)
        assert refusal("vrt_dump.py", "--pcap", str(path)).endswith("%s: %s" % (path, message))


@pytest.fixture
def empty_capture(tmp_path):
    capture = tmp_path / "capture.pcap"
    capture.write_bytes(struct.pack("<IHHiIII", vrt_dump.PCAP_MAGIC_LE, 2, 4, 0, 0, 65535, 1))
    return str(capture)


def test_vrt_dump_into_a_reader_that_stops_early(empty_capture):
    reader, writer = os.pipe()
    os.close(reader)
    try:
        done = subprocess.run([sys.executable, os.path.join(TOOLS, "vrt_dump.py"),
                               "--pcap", empty_capture], stdout=writer, stderr=subprocess.PIPE,
                              text=True, timeout=60)
    finally:
        os.close(writer)
    assert done.stderr == ""


def test_iq_verify_without_its_capture(tmp_path):
    prefix = str(tmp_path / "cap")
    assert prefix + ".json: No such file" in refusal("iq_verify.py", "check", prefix)
    for mode in ("analyze", "fm"):
        assert prefix + ".sc16: No such file" in refusal("iq_verify.py", mode, "--rate",
                                                         "1920000", prefix)
    for text in ("", "{}", "[]", '{"rate": 1920000.0, "recvs": [['):
        (tmp_path / "cap.json").write_text(text)
        assert "cap.json: not from a capture, or damaged" in refusal("iq_verify.py", "check",
                                                                     prefix)
    for length in (0, 4001):
        (tmp_path / "cap.sc16").write_bytes(bytes(length))
        for mode in ("analyze", "fm"):
            assert "the capture is too short" in refusal("iq_verify.py", mode, "--rate",
                                                         "1920000", prefix)


def test_iq_verify_with_an_offset_outside_the_capture(tmp_path):
    (tmp_path / "cap.sc16").write_bytes(bytes(4000))
    assert "is outside the capture" in refusal("iq_verify.py", "fm", "--rate", "1920000",
                                               "--fm-offset", "2e6", str(tmp_path / "cap"))


def test_rx_delay_measure_without_a_board(unused_port, soapy_env):
    pytest.importorskip("SoapySDR")
    message = refusal("rx_delay_measure.py", "--args",
                      "driver=plutosky,addr=127.0.0.1,port=%d" % unused_port, env=soapy_env)
    assert "cannot reach 127.0.0.1" in message


def test_a_second_stand_in_on_the_same_port_is_refused(daemon):
    message = refusal("fake_daemon.py", "--control-port", str(daemon.port),
                      "--discovery-port", "0")
    assert message.endswith("cannot listen on 127.0.0.1:%d: Address already in use" % daemon.port)
    message = refusal("fake_daemon.py", "--bind", FOREIGN_ADDRESS, "--control-port", "5000")
    assert message.endswith("cannot listen on %s:5000: Cannot assign requested address"
                            % FOREIGN_ADDRESS)


def test_a_stand_in_whose_discovery_port_is_taken():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("127.0.0.1", 0))
        port = other.getsockname()[1]
        message = refusal("fake_daemon.py", "--control-port", "0", "--discovery-port", str(port))
    assert message.endswith("cannot listen on 127.0.0.1:%d: Address already in use" % port)


def test_a_stand_in_without_its_source(tmp_path):
    missing = str(tmp_path / "missing.wav")
    assert missing + ": No such file" in refusal("fake_daemon.py", "--source", missing)
    for name, content, reason in (("text.wav", "no sound", "file does not start with RIFF id"),
                                  ("empty.wav", "", "the file is cut short"),
                                  ("text.npy", "no samples", ""),
                                  ("samples.raw", "", "neither an .npy nor a .wav file")):
        path = tmp_path / name
        path.write_text(content)
        assert "error: %s: %s" % (path, reason) in refusal("fake_daemon.py", "--source",
                                                           str(path))


def test_a_stand_in_with_arguments_that_make_no_sense():
    for option, value, message in (
            ("--control-port", "99999", "invalid port value: '99999'"),
            ("--discovery-port", "-1", "invalid port value: '-1'"),
            ("--bind", "::1", "cannot listen on ::1: "),
            ("--refuse", "start_stream:x", "'start_stream:x' is not of the form REQUEST[:N]"),
            ("--delay", "start_stream", "'start_stream' is not of the form REQUEST:MS")):
        assert message in refusal("fake_daemon.py", option, value)


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
def test_output_that_cannot_be_written(empty_capture):
    with open("/dev/full", "w") as full:
        done = subprocess.run([sys.executable, os.path.join(TOOLS, "vrt_dump.py"),
                               "--pcap", empty_capture], stdout=full, stderr=subprocess.PIPE,
                              text=True, timeout=60)
    assert done.returncode == 2
    assert done.stderr.count("\n") == 1 and "No space left" in done.stderr


def test_a_closed_standard_output(empty_capture):
    # Exit code 1 says that the capture has no packets.
    done = subprocess.run(["sh", "-c", 'exec "$0" "$@" >&-', sys.executable,
                           os.path.join(TOOLS, "vrt_dump.py"), "--pcap", empty_capture],
                          stderr=subprocess.PIPE, text=True, timeout=60)
    assert (done.returncode, done.stderr) == (1, "")


@pytest.mark.parametrize("tool,module,args,package", [
    ("vrt_bench.py", "grpc", (), "grpcio and protobuf"),
    ("fake_daemon.py", "google.protobuf", (), "grpcio and protobuf"),
    ("vrt_dump.py", "numpy", ("--listen", "127.0.0.1:0", "--npy", "out.npy"), "numpy"),
    ("iq_verify.py", "numpy", (), "numpy"),
    ("rx_delay_measure.py", "SoapySDR", ("--args", "driver=plutosky"), "SoapySDR for Python")])
def test_a_missing_package_is_named(tool, module, args, package):
    # An entry of None makes the import fail as if the package were not there.
    program = ("import runpy, sys; name, *sys.argv = sys.argv[1:]; sys.modules[name] = None; "
               "sys.path.insert(0, %r); runpy.run_path(sys.argv[0], run_name='__main__')" % TOOLS)
    done = subprocess.run([sys.executable, "-c", program, module, os.path.join(TOOLS, tool), *args],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 2, done.stdout + done.stderr
    assert done.stderr.startswith(tool + ": error: ")
    assert "This needs" in done.stderr and package in done.stderr
