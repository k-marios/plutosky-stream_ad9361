# AD9361 PHY and SPI cores

`phy.py`, `spi.py` and `prbs.py` come from the LiteX-M2SDR project
(Enjoy-Digital, BSD-2-Clause, commit 8c363ec6). [NOTICE](../../../../NOTICE) has
the licence text. `spi.py` is unchanged from upstream; `phy.py` and `prbs.py` have local
changes:

- `phy.py` adds an optional `IDDR` receive capture (with a fabric capture
  fallback), the receive delay register kept for register-map compatibility
  though the capture path instantiates no IDELAYE2, a receive pin-activity
  probe and snapshot debug taps, the `IBUFDS_IBUFDISABLE` interlock that
  disables the DATA_CLK input buffer while the chip is held in reset or
  disabled, and the `rfic` reset hold driven by the clock supervisor.
- `prbs.py` adds the word-level `AD9361PRBSWordGenerator` and
  `AD9361PRBSWordChecker`, which generate and validate both slots of each PHY
  word in 1R1T and 2R2T modes alongside the upstream generator and checker.

They provide:

- `phy.py`: the full-duplex LVDS PHY (1R1T and 2R2T), with 12-bit I/Q stream
  endpoints in the `rfic` clock domain recovered from DATA_CLK.
- `spi.py`: the 24-bit SPI master.
- `prbs.py`: the PRBS generator and checker for interface bring-up.

The M2SDR `core.py` (PCIe DMA packer) is not included.
