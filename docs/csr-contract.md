# FPGA registers

The FPGA's control and status registers (CSR) are at `0x43C00000` in the
processor's memory, 32 bits per word. The daemon looks up each register by its
name in `csr.json`, which the gateware build writes. The names are therefore the
contract between the two, and the addresses can change. If a register that the
daemon needs is missing, the daemon does not start. Names follow LiteX,
`<core>_<register>`.

Only root can reach the registers: the daemon through `/dev/uio0`, or through
`/dev/mem` without the option `--uio`. While a stream runs, the kernel's
[Ethernet driver](slot-ioctl.md) also uses its registers, to hand over the slots.
The daemon gives it their offsets.

| Group | Registers | Purpose |
|---|---|---|
| Identity | `soc_magic_value`, `soc_version_value` | `0x50534B53` ("PSKS") and the CSR layout version, 3. The daemon refuses any other version. |
| Constants | `channels`, `rx_streams`, `tx_streams` | RF channels and stream instances in the bitstream. They are entries under `constants` in `csr.json`, not registers |
| Timebase | `timebase_*` | 64-bit counter of radio samples, with latch, load and a load armed for a given count |
| Rate filter | `rate_filter_*` | Ratio of radio samples to stream samples for each direction, and the filter coefficients. Optional. |
| Slot pool | `slots_*` | Where the slot rings sit in DDR |
| Receive | `rxpkt{N}_*` | Packetizer per receive stream: format, channels, frame template, slot range, counters |
| Transmit | `txpkt{M}_*` | Depacketizer per transmit stream: format, channels, stream id, submit queue, counters |
| AD9361 family | `ad9361_*` | SPI, control pins, PHY mode, PRBS/pattern sources, RX snapshot, clock supervisor, receive delay compatibility register |

- `rxpkt{N}_header` holds the frame template, 72 bytes in 18 words. The first 66
  bytes are the headers of a frame, from the destination MAC address to the VITA
  timestamp. The packetizer fills in the packet count, the packet size and the
  timestamp. The rest is not used.
- Stream settings must be written while the stream is disabled. They apply at
  the next enable.
- A register wider than one word spans consecutive words, most significant
  first. Each word takes effect when it is written, so write such a register
  only while nothing uses it.
- Reading `txpkt{M}_consumed` removes an entry from the queue of finished slots.
  Do not read it while a transmit stream runs, for example to print all
  registers: the driver would lose that slot.
- `N` and `M` count the stream instances from 0. The released bitstream has one
  of each.

This table is only an overview. `daemon/tests/fixtures/gateware_csr.json` lists all
registers of the released bitstream with their addresses.
[gateware/README.md](../gateware/README.md#changing-registers) says how to get
their bit fields and descriptions, and what to do to change a register.

## Diagnostic and compatibility registers

The released bitstream has some hardware for tests, and a few registers that have
no use any more and are kept so that the register map stays the same.

- **RX snapshot capture engine** (`ad9361_rx_snapshot_*`): captures 256
  consecutive `rfic` cycles of the PHY's receive debug signals and assembled
  beats. `ad9361_rx_snapshot_ctrl.arm` starts one capture,
  `ad9361_rx_snapshot_status.done` reports it, and
  `ad9361_rx_snapshot_index` selects the word read from
  `ad9361_rx_snapshot_word_lo` and `ad9361_rx_snapshot_word_hi`.
- **TX PRBS and constant-pattern source** (`ad9361_test.tx_source`,
  `ad9361_tx_pattern`, `ad9361_prbs_rx`): `tx_source` selects the stream (0),
  the PRBS generator (1) or a constant pattern (2), whose I/Q sample comes from
  `ad9361_tx_pattern`. The daemon uses these, with `ad9361_prbs_rx` and the
  activity counters, during interface calibration and the diagnostic modes.
- **Clock supervisor controls** (`ad9361_clock_supervisor_*`): `force_hold`
  keeps the `rfic` domain in reset; the daemon holds it through chip
  initialisation and releases it afterwards. `supervisor_enable` defaults to 1;
  writing 0 bypasses the supervisor and lets the domain release without a
  valid DATA_CLK, which is for tests only. Leave it at 1 on a deployed board.
  The other registers report state, rate, epoch, reset counts and window
  telemetry.
- **`ad9361_rx_idelay`**: a compatibility register. The current PHY
  instantiates no IDELAYE2 primitives, so writes to it have no effect;
  interface alignment uses the AD9361's own LVDS delay registers and the
  daemon's calibration.
- **`ctrl_reset`, `ctrl_scratch`, `ctrl_bus_errors`**: registers that LiteX adds.
  Writing `ctrl_reset` has no effect. The register bus and the streaming cores
  are reset by the processing system alone, through `FCLK_RESET0`. Stop all
  streams before asserting that reset by hand: one that cuts a transfer to or
  from memory leaves the memory port waiting, and no stream works after it.

The CSR bridge decodes any write with a non-zero byte select as a full 32-bit
write and ignores byte enables. The daemon only makes 32-bit accesses; an 8-
or 16-bit write from a debug tool such as `devmem` overwrites the other bytes
of the register.
