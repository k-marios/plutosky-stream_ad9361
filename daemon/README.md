# plutosky-streamd

The daemon that runs on the board. It starts the AD9361 or AD9363 transceiver (the
RFIC), configures the FPGA's stream cores and the kernel's packet path, and serves
the [control protocol](../docs/control-protocol.md) and a UDP discovery responder.
Sample data does not pass through it: once a stream runs, frames move between the
Ethernet controller and the FPGA without it.

It finds every FPGA register by name in the `csr.json` from the gateware build,
so one binary serves any bitstream that exports the names in the
[CSR contract](../docs/csr-contract.md).

The control protocol and discovery have no authentication; see the
[security notes](../docs/security.md).

## Options

On the board, the options are in `DAEMON_OPTS` in `/opt/plutosky/config`.
[docs/install-sd.md](../docs/install-sd.md#change-the-settings) explains how to
change them. `--help` lists all of them, and `--version` shows the daemon's version.

| Option | Default | Meaning |
|---|---|---|
| `--csr-json <PATH>` | required | Register map of the bitstream |
| `--uio <PATH>` | `/dev/mem` is used | UIO device for the registers. The board uses `/dev/uio0` |
| `--csr-base <ADDR>` | from the register map | Physical address of the registers |
| `--gemslot <PATH>` | `/dev/gemslot0` | [Slot device](../docs/slot-ioctl.md) of the Ethernet driver |
| `--bind <ADDR>` | `0.0.0.0` | Address the daemon listens on. The board must have it when the daemon starts |
| `--control-port <PORT>` | `30000` | TCP port of the control service |
| `--discovery-port <PORT>` | `30001` | UDP port for discovery |
| `--max-sessions <N>` | `8` | Most open sessions, `0` for no limit |
| `--interface <NAME>` | `eth0` | Ethernet interface. Its MAC address goes into the discovery reply, and its MTU limits the MTU of a stream |
| `--sample-rate-hz <HZ>` | `10000000` | Sample rate at the start, at least 2083334 on the board. Clients can set lower rates later |
| `--chip <MODEL>` | `ad9361` | RFIC model, `ad9361` or `ad9363` |
| `--ref-clk-hz <HZ>` | `40000000` | Reference clock of the RFIC |
| `--channels <N>` | from the register map | Refuse to start if the bitstream has another number of channels |
| `--rx-only-calibration` | off | Align the receive interface only. Transmit streams are refused |
| `--fake` | off | Run without a board, for tests on a computer |

The RFIC model is a setting because the chip reports the same product id on every
part of the family. `ad9361` allows 70 MHz to 6 GHz and up to 56 MHz of analog
bandwidth, `ad9363` 325 MHz to 3.8 GHz and up to 20 MHz. The limits that clients see
follow this setting.

These are for diagnosis, not for normal use: `--probe-interface`, `--hold-rx-prbs`,
`--rx-prbs`, `--skip-interface-calibration`, `--allow-uncalibrated-tx`,
`--tx-analog-on-during-calibration` and `--ad9361-flags`.

## Calibration at the start

The RFIC and the FPGA exchange samples over fast LVDS lines, and their timing must be
set at every start. The daemon sends a known test pattern (PRBS) over them at each
delay setting and takes the middle of the range that works, which is called the eye.

It aligns receive first and then transmit. If it finds no eye for transmit, it writes
that to the log and receive still works: the daemon reports `tx_calibrated=false` and
refuses transmit streams, because their timing would be unknown. `--rx-only-calibration`
leaves the transmit part out, and `--allow-uncalibrated-tx` lifts the refusal, for
diagnosis only.

The transmitters send a test tone while they are calibrated, at every start of the
daemon. See the notes on [transmit](../docs/board.md) before you connect an amplifier
or an antenna.

### Diagnostic modes

| Option | What it does |
|---|---|
| `--probe-interface` | Sends test patterns through the FPGA and through the RFIC, prints what came back and exits. Use dummy loads on both transmit ports |
| `--hold-rx-prbs` | Starts without calibration, with the RFIC's receive test pattern on |
| `--rx-prbs` | Calibrates receive, then turns the test pattern on, so that a computer can check the whole receive path. Transmit streams are refused |

Stop the daemon before you use one of them, because only one program at a time can
open the slot device. On the board:

```sh
/etc/init.d/S99plutosky stop
/opt/plutosky/daemon --csr-json /opt/plutosky/csr.json --uio /dev/uio0 --chip ad9361 --probe-interface
/etc/init.d/S99plutosky start
```

The other two run until you press Ctrl+C.

## Running on the board

`/etc/init.d/S99plutosky` sets the address of `eth0` and the priority of the kernel's
pump thread, and starts the daemon with `DAEMON_OPTS` under a supervisor. Both run as
root. `/var/run/plutosky.pid` holds the process id of the supervisor.

When the daemon ends with an error, the supervisor starts it again:

- The first delay is 1 s, and it doubles after each fast failure, which is a run of
  less than 30 s. A longer run sets the delay and the count back.
- After the fifth fast failure in a row the supervisor gives up: it logs the exit
  status and ends. With these defaults the delays are 1, 2, 4 and 8 s.
- When the daemon ends without an error, as after `--probe-interface`, it is not
  started again.

These settings in `/opt/plutosky/config` change that. An environment variable of the
same name goes before the file.

| Setting | Default | Meaning |
|---|---|---|
| `SUPERVISE_MAX_FAILURES` | 5 | Fast failures in a row before the supervisor gives up |
| `SUPERVISE_BACKOFF_MAX` | 16 | Longest delay in seconds |
| `SUPERVISE_STABLE_SECONDS` | 30 | A run of this length is no fast failure |

`/etc/init.d/S99plutosky stop` stops the supervisor and the daemon, also during a
delay. It uses `SIGKILL` if one of them does not end within about five seconds.

## Building

The board binary is a static executable. [docs/build.md](../docs/build.md) lists the
tools that it needs. In the top directory of the repository, run:

```sh
make daemon
```

It uses `cargo-zigbuild` and keeps the paths of your computer out of the binary. The
commands below run in `daemon/`. If you call cargo yourself for a binary that you
publish, pass the same path options:

```sh
RUSTFLAGS="--remap-path-prefix=$HOME=/builder --remap-path-prefix=$(dirname "$PWD")=/plutosky-stream --remap-path-prefix=$PWD/target=/build-target --remap-path-prefix=$HOME/.cargo=/cargo" \
  cargo zigbuild --release --target armv7-unknown-linux-musleabihf --locked
```

The tests need no board:

```sh
cargo test --release
```

`--fake` runs the daemon on a computer, with stand-ins for the radio, the FPGA and the
kernel:

```sh
cargo run --release -- --fake --bind 127.0.0.1 --csr-json tests/fixtures/csr.json
```

It answers control calls and discovery like a board, on port 30000. For streams with
samples on a computer, use [`tools/fake_daemon.py`](../tools/README.md) instead.
