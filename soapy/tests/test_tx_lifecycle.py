"""Check physical TX attenuation and the packet size of every kind of stream
against the fake daemon, without RF hardware.

Build the fake host daemon first (see daemon/README.md), then run this from the
clone root with the module in the SoapySDR plugin path:

    SOAPY_SDR_PLUGIN_PATH=$PWD/soapy/build \\
        python soapy/tests/test_tx_lifecycle.py \\
        --daemon daemon/target/release/plutosky-streamd \\
        --csr-json daemon/tests/fixtures/csr.json
"""

import argparse
import os
import pathlib
import socket
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_DAEMON = ROOT / "daemon" / "target" / "release" / "plutosky-streamd"
DEFAULT_CSR_JSON = ROOT / "daemon" / "tests" / "fixtures" / "csr.json"
TOOLS = ROOT / "tools"
# An installed copy of the module would otherwise be used instead of the build
# under test.
os.environ.setdefault("SOAPY_SDR_PLUGIN_PATH", str(ROOT / "soapy" / "build"))
os.environ.setdefault("SOAPY_SDR_ROOT", str(ROOT / "soapy" / "build"))

sys.path.insert(0, str(TOOLS))

import SoapySDR

import vita

# Query the daemon from a helper process so the test can observe physical gain
# alongside the module.
GAIN_HELPER = r"""
import sys
sys.path.insert(0, sys.argv[1])
from control import ControlClient
client = ControlClient("127.0.0.1", port=int(sys.argv[2]))
try:
    print(client.request("get_gain", dir="tx", chan=0)["db"])
finally:
    client.close()
"""


def physical_gain(port):
    completed = subprocess.run([sys.executable, "-c", GAIN_HELPER, str(TOOLS), str(port)],
                               capture_output=True, text=True, timeout=20)
    if completed.returncode != 0:
        raise RuntimeError("gain observer failed:\n" + completed.stderr)
    return float(completed.stdout.strip().splitlines()[-1])


def wait_for_gain(port, expected, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    value = physical_gain(port)
    while value != expected and time.monotonic() < deadline:
        time.sleep(0.05)
        value = physical_gain(port)
    if value != expected:
        raise AssertionError(f"physical TX gain {value} != {expected}")


def wait_for_port(port, process, timeout_s=15.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"fake daemon exited with status {process.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("fake daemon did not start listening")


def check_packet_sizes(device):
    """Opens a stream of every wire format, channel count and MTU. The module
    refuses a packet size of the daemon's that it cannot use."""
    mtus = next(list(info.options) for info in device.getStreamArgsInfo(SoapySDR.SOAPY_SDR_RX, 0)
                if info.key == "mtu")
    assert mtus
    for direction in (SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_TX):
        for wire in vita.FORMATS:
            for mtu in mtus:
                for channels in ([0], [1], [0, 1]):
                    stream = device.setupStream(direction, SoapySDR.SOAPY_SDR_CF32, channels,
                                                {"wire": wire, "mtu": mtu})
                    elems = device.getStreamMTU(stream)
                    device.closeStream(stream)
                    assert elems == vita.samples_per_packet(wire, int(mtu)) // len(channels)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--daemon", default=str(DEFAULT_DAEMON))
    parser.add_argument("--csr-json", default=str(DEFAULT_CSR_JSON))
    args = parser.parse_args()
    if not pathlib.Path(args.daemon).is_file():
        parser.error(f"fake daemon not found at {args.daemon}; build it first")

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    daemon = subprocess.Popen([
        args.daemon, "--fake", "--csr-json", args.csr_json,
        "--control-port", str(port), "--discovery-port", "0",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for_port(port, daemon)

        device = SoapySDR.Device(f"driver=plutosky,addr=127.0.0.1,port={port}")
        rx_gain_range = device.getGainRange(SoapySDR.SOAPY_SDR_RX, 0)
        assert rx_gain_range.minimum() == -10.0
        assert rx_gain_range.maximum() == 73.0
        assert rx_gain_range.step() == 1.0
        gain_range = device.getGainRange(SoapySDR.SOAPY_SDR_TX, 0)
        assert gain_range.minimum() == 0.0
        assert gain_range.maximum() == 89.75
        try:
            device.setGain(SoapySDR.SOAPY_SDR_TX, 0, -16.0)
        except RuntimeError:
            pass
        else:
            raise AssertionError("legacy negative TX gain was accepted")
        for direction in (SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_TX):
            device.setFrequency(direction, 0, 915e6)
            assert device.getFrequency(direction, 0) == 915e6
            device.setBandwidth(direction, 0, 5e6)
            assert device.getBandwidth(direction, 0) > 0
        device.setGainMode(SoapySDR.SOAPY_SDR_RX, 0, False)
        device.setGain(SoapySDR.SOAPY_SDR_RX, 0, 30)
        assert device.getGain(SoapySDR.SOAPY_SDR_RX, 0) == 30

        # The TX gain request is held back until transmit is enabled, so the
        # daemon still reports its unchanged live attenuation.
        device.setGain(SoapySDR.SOAPY_SDR_TX, 0, 73.75)
        assert device.getGain(SoapySDR.SOAPY_SDR_TX, 0) == 0.0
        assert physical_gain(port) == 0.0

        stream = device.setupStream(SoapySDR.SOAPY_SDR_TX, SoapySDR.SOAPY_SDR_CF32, [0])
        assert physical_gain(port) == 0.0
        device.activateStream(stream)
        assert physical_gain(port) == 73.75

        # Deactivating an idle burst parks the stream; the module mutes it when
        # the parking timer stops the daemon stream.
        device.deactivateStream(stream)
        wait_for_gain(port, 0.0)

        device.activateStream(stream)
        assert physical_gain(port) == 73.75

        device.closeStream(stream)
        assert physical_gain(port) == 0.0

        check_packet_sizes(device)
        del device
        print("TX configuration, empty activation, restart, close mute and packet size "
              "checks passed")
    finally:
        daemon.terminate()
        try:
            daemon.wait(timeout=5)
        except subprocess.TimeoutExpired:
            daemon.kill()
            daemon.wait()


if __name__ == "__main__":
    main()
