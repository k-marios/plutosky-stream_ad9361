# Gateware

The FPGA design for the Zynq-7020, written in Python with Migen and LiteX. It writes
received samples as complete Ethernet frames into slots in memory, and the Ethernet
controller sends them from there. In the other direction it reads the host's frames from
slots and plays each at its timestamp. The processor passes only slot numbers between the
two and copies no samples. The timestamps count radio samples on a 64-bit counter, the
timebase.

[docs/wire-formats.md](../docs/wire-formats.md) describes the packets, and
[docs/csr-contract.md](../docs/csr-contract.md) the registers through which the daemon and
the Ethernet driver use the design.

## Blocks

```text
receive:   transceiver > PHY > decimator > packetizer > write master > memory
transmit:  memory > read master > depacketizer > interpolator > PHY > transceiver
```

| File | Content |
|---|---|
| `soc/targets/plutosky_stream.py` | Top level: connects the blocks, sets the clocks and timing constraints, and is the program that builds the design |
| `soc/platforms/plutosky_7020.py`, `soc/ps7_config.py` | Pins and I/O standards, settings of the processing system |
| `soc/cores/ad9361/` | LVDS PHY, SPI and test pattern cores ([README](soc/cores/ad9361/README.md)) |
| `soc/cores/ad9361_glue.py` | Control pins and registers of the transceiver, test sources for transmit, capture memory for receive |
| `soc/cores/clock_supervisor.py` | Holds the `rfic` clock domain in reset until the transceiver's clock is good |
| `cores/rfic_stream.py`, `cores/timebase.py` | Words of the PHY to samples and back, the 64-bit sample counter |
| `cores/rate_filter.py` | Decimator and interpolator for sample rates below that of the radio, by a whole number from 1 to 32 |
| `cores/rx_packetizer.py` | Samples to Ethernet frames, one instance for each receive stream |
| `cores/tx_depacketizer.py` | Frames to samples, and their release on time, one instance for each transmit stream |
| `cores/sample_packer.py` | The wire formats `cs12`, `cs8` and `bfp8` |
| `cores/axi_hp_master.py` | Write master (port HP0) and read master (HP2) for the memory |
| `cores/slot_pool.py`, `cores/csr_bridge.py`, `soc/cores/soc_magic.py` | Place of the slots in memory, bridge from the processor to the registers, version of the register layout |
| `cores/fifo.py`, `cores/cdc.py` | Queues, also between clocks, and marks for the constraints of the clock crossings |

The released bitstream has one receive and one transmit stream, each with one or two
channels. It uses about 17% of the logic cells (LUTs), 41% of the block RAM and 26% of the
DSP blocks.

## Clocks

| Domain | Source | Frequency | Used for |
|---|---|---|---|
| `sys` | FCLK0 of the processing system | 50 MHz | Registers, SPI, clock supervisor |
| `stream` | FCLK1 of the processing system | 100 MHz | Building and reading frames, access to memory |
| `rfic` | DATA_CLK of the transceiver | Up to 61.44 MHz | PHY, rate filter, timebase, start and release of packets |

DATA_CLK is four times the radio's sample rate up to 15.36 MS/s, where the transceiver
carries two channels, and twice above that. In a bitstream built with `--one-channel` it is
always twice the rate.

Vivado treats the domains as unrelated. Registers cross into the other domains through
synchronisers, and samples, packet headers and submitted slots through the queues of
`cores/fifo.py`. Two memories are also written in one domain and read in another: that for
the filter coefficients and the capture memory. The Gray-coded pointers of the queues have a limit for their skew, which
the target sets for each signal marked in `cores/cdc.py`.

The first-stage boot loader is the vendor's and does not use the settings in
`soc/ps7_config.py`. It leaves FCLK0 at 100 MHz and FCLK1 at 200 MHz. The FPGA runs
faster than its timing allows until Linux sets the right frequencies early in its start.
They are in `firmware/kernel/dts/plutosky-stream-split.dts`, from which the card's
`devicetree.dtb` is built. `plutosky-stream.dts` alone does not set them.

To use other clocks, add the target's options `--sys-clk-freq` and `--stream-clk-freq` in
`firmware/scripts/build-bitstream.sh`, and set `assigned-clock-rates` in
`plutosky-stream-split.dts` to the same values. Use only 200 MHz divided by a whole number
up to 63, such as 100, 66.666666 or 50 MHz. The target rounds other values to one of these
without a message, and the FPGA could then run faster than it was built for. Afterwards run
`make bitstream`, `make kernel` and `make firmware`.

## Building

`make bitstream` in the top directory builds the bitstream and its register map with
Vivado, and `make firmware` puts both into the card's files, as
[docs/build.md](../docs/build.md) describes.
[soc/OPENXC7.md](soc/OPENXC7.md) describes an experimental build with open tools.

Without either, the target writes the Verilog, the Vivado project and the register map in
a few seconds. This needs Python 3.11 or newer and git. In `gateware/`:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m soc.targets.plutosky_stream --build --no-compile \
    --rx-streams 1 --tx-streams 1 --rx-iddr --output-dir build/plutosky_stream
```

The Verilog is then in `build/plutosky_stream/gateware/`, and the register map is
`build/plutosky_stream/csr.json`. These are the options of the released bitstream. Without
them the target makes two streams in each direction and captures the receive data without
the IDDR inputs. The daemon needs a transmit stream for each receive stream. `--help` lists
all options.

## Changing registers

1. Add the `CSRStorage` or `CSRStatus` to its core, take it to the clock domain that uses
   it, and test it in `tests/`. The daemon finds it as `<core>_<register>`.
2. Add 1 to `SOC_VERSION` in `soc/cores/soc_magic.py`, and set `SOC_LAYOUT_VERSION` in
   `daemon/src/csr.rs` and `FAKE_SOC_VERSION` in `daemon/src/fake_gateware.rs` to the same
   number. A daemon does not start with a bitstream of another version.
3. Run `firmware/scripts/gen-csr-fixture.sh` in the top directory. It writes the new
   register map to `daemon/tests/fixtures/gateware_csr.json`, against which the daemon is
   tested.
4. If the daemon uses the register, add its name to `stream/regs.rs`, `time.rs`,
   `rate_filter.rs` or `ad9361/platform.rs` in `daemon/src/`, and to
   `daemon/tests/fixtures/csr.json`, which is written by hand. If the Ethernet driver uses it, change `struct gemslot_stream_config`
   in the kernel patch and in `daemon/src/gem/ioctl.rs`.
5. Update [docs/csr-contract.md](../docs/csr-contract.md), and run `cargo test` in
   `daemon/`.
6. Run `make bitstream`, `make daemon` and `make firmware`, and put the new files from
   `build/sd/` on the card.

To get all registers with their bit fields and descriptions, add
`--soc-svd registers.svd` to the command under [Building](#building).

`requirements.txt` pins LiteX and Migen to git commits. `soc/cores/ad9361_glue.py` looks
into Migen's internal structures to find the `rfic` clock domain, so check it when you move
to a newer version.

## Simulation

The tests run in `gateware/` with the virtual environment from above and need no board.

```sh
.venv/bin/python -m pytest -q tests/test_fifo.py     # one file
.venv/bin/python -m pytest -q -m "not slow"          # all but the longest, about 40 minutes
.venv/bin/python -m pytest -q -m slow                # the longest, some hours
```

| Tests | What they check |
|---|---|
| `test_tx_depacketizer` (17 min), `test_split_rate` (3 min) | Release on time, late packets, gaps, end of burst, restart, also with a rate ratio |
| `test_rx_packetizer` (12 min) | Frames byte for byte, start at a set time, overflow, slots, restart |
| `test_end_to_end` (4 min), `test_line_rate` (slow) | A packet through both directions, a millisecond of both directions at the full rate of the Ethernet link |
| `test_sample_packer`, `test_shared_vectors` | The formats against `tests/golden.py` and the vectors in `tools/vectors/` |
| `test_rate_filter`, `test_rate_filter_verilog` | The filters against an integer model, also as generated Verilog |
| `test_ad9361_2r2t`, `test_prbs_word`, `test_rfic_stream` | The PHY with its pins, the test pattern, words of the PHY to samples |
| `test_axi_hp_master`, `test_fifo`, `test_csr_bridge`, `test_timebase`, `test_tx_mux` | Single blocks |
| `test_clock_supervisor`, `test_clock_supervisor_verilog` | The measured clock rate, when the radio's clock domain is released and held, also at the slowest rates and with noise |
| `test_ps7_config`, `test_cdc_constraints`, `test_soc_resets`, `test_platform_io` | Clocks, constraints, resets and I/O standards |

The times are for one process on a laptop. `test_ad9361_2r2t`,
`test_rate_filter_verilog` and `test_clock_supervisor_verilog` need Icarus Verilog
(`sudo apt install iverilog`) and are skipped without it.
