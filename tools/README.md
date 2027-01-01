# Host tools

Python programs for testing and measuring. To use the board with SoapySDR programs you
need none of them. Run the commands below from the top directory of the repository.

| Tool | Purpose | Needs |
|---|---|---|
| `fake_daemon.py` | Stands in for the board | `grpcio`, `protobuf` |
| `vrt_bench.py` | Receives a stream without SoapySDR and counts what is lost | `grpcio`, `protobuf` |
| `vrt_dump.py` | Prints the packets of a stream, from a capture file or a UDP port | `numpy` for `--npy` |
| `rx_delay_measure.py` | Measures the delay from transmit to receive | A board, `numpy`, SoapySDR for Python |
| `iq_verify.py` | Records samples through UHD and checks them | `numpy`; `capture` also UHD for Python and SoapyUHD |
| `gen_vectors.py` | Writes `vectors/wire_formats.json`, which the tests of all parts share | |
| `gen_proto.sh` | Writes `control.desc` from `proto/plutosky/v1/control.proto` | `protoc` |

`control.py`, `vita.py`, `udp_socket.py` and `cli.py` are used by the others. On Ubuntu 24.04:

```sh
sudo apt install python3-grpcio python3-protobuf python3-numpy python3-soapysdr python3-pytest
```

`iq_verify.py capture` and the tests of the module with UHD also need
`python3-uhd uhd-soapysdr uhd-host`.

`--help` lists the options of the first five tools. When one of them cannot do its work, for
example because no board answers or a file is missing, it says why and ends with exit code 2.
`vrt_bench.py`, `vrt_dump.py` and `iq_verify.py check` end with exit code 1 when they did
run but received nothing or found a fault.

## Without a board

Start the stand-in in one terminal and stop it with Ctrl+C:

```sh
python3 tools/fake_daemon.py --max-pps 0
```

It answers on 127.0.0.1 only. Receive streams carry a tone, and what is transmitted is
checked but not received again. It keeps up to about 1 MS/s, and without `--max-pps 0`
only to 2000 packets per second. Unlike a board, it takes sample rates only from
520.834 kS/s, has only the setting `gain_mode`, and also takes an MTU of 9000. In another
terminal:

```sh
SoapySDRUtil --find="driver=plutosky"
python3 tools/vrt_bench.py --rate 1000000 --secs 3
```

## With a board

`vrt_bench.py` sets the sample rate and opens a receive stream, so no other program may be
streaming. `lost` in its last lines counts missing packets, and `socket_drops` those that
the computer itself was too slow for:

```sh
python3 tools/vrt_bench.py --addr 192.168.200.10 --rate 5000000 --secs 10
```

`vrt_dump.py` reads what `tcpdump` recorded while another program was streaming. Put the
name of the computer's network interface in place of `eth0`:

```sh
sudo tcpdump -i eth0 -c 1000 -w capture.pcap udp and host 192.168.200.10
python3 tools/vrt_dump.py --pcap capture.pcap --samples 4
```

`rx_delay_measure.py` transmits short bursts, at 915 MHz unless `--freq` says otherwise.
Connect TX1 to RX1 with a cable and at least 30 dB of attenuation first:

```sh
python3 tools/rx_delay_measure.py --args driver=plutosky,addr=192.168.200.10
```

`iq_verify.py capture` writes `cap.sc16`, 4 bytes per sample, and `cap.json`. The other
modes read them: `check` looks for gaps, `analyze` shows the spectrum and can search for an
LTE cell, and `fm` looks for the pilot tone of an FM station:

```sh
python3 tools/iq_verify.py capture --args "type=soapy,driver=plutosky,addr=192.168.200.10" \
    --rate 1920000 --freq 100e6 --seconds 2 cap
python3 tools/iq_verify.py analyze --rate 1920000 cap
```

## Tests

No test needs a board. The Python tests need the packages above and a build of the module.
They use `soapy/build` and not an installed module. Those in `tools/tests` build it if it is
missing, and take the directory in `PLUTOSKY_BUILD_DIR` instead if that is set.

```sh
make test                                   # daemon, module, Ethernet driver; needs Rust
python3 -m pytest tools/tests               # tools, module, image scripts; about 5 minutes
export SOAPY_SDR_PLUGIN_PATH=$PWD/soapy/build SOAPY_SDR_ROOT=$PWD/soapy/build
python3 -m pytest soapy/tests               # module; about 2 minutes
python3 soapy/tests/test_tx_lifecycle.py    # module with the daemon that make test built
```

Tests whose optional parts are missing are skipped. These parts are SoapySDR for Python, UHD
for Python with SoapyUHD and UHD's example programs, `protoc`, and for the image scripts
`fakeroot`, `cpio`, `curl` and `unzip`. With `PLUTOSKY_REQUIRE_UHD=1` in the environment,
missing UHD parts are a failure instead.

[gateware/README.md](../gateware/README.md#simulation) has the simulations of the FPGA
design.
