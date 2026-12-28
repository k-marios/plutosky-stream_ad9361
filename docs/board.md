# Board notes

The PlutoSky R1 has a Zynq XC7Z020 (two ARM Cortex-A9 cores and the FPGA), 1 GB of DDR3
memory, an AD9361 transceiver and gigabit Ethernet.

Channel 0 uses the ports RX1 and TX1, channel 1 uses RX2 and TX2.

## Transmit ports

- **The transmit amplifiers are always on.** The current board revision has a PGA-102+
  amplifier at each transmit port, and it cannot be switched off. A transmit gain of 0 dB
  is the maximum attenuation before it, not silence.
- **The transmitters send a test tone when they are calibrated**: at every start of the
  daemon, when a sample-rate change crosses 15.36 MS/s, and when the transmit frequency
  moves by more than 100 MHz. The daemon sets the maximum attenuation first. The level
  that is left has not been measured, so fit a dummy load or an attenuator to both
  transmit ports for the first start.
- **The output for switching an external amplifier (PTT) is not used.** The board holds it
  off. Switch such an amplifier in another way.

## Transceiver

The board has the AD9361, not the AD9363 of the PlutoSDR. The chip cannot tell which of
the two it is, so the daemon has the option `--chip`, with `ad9361` as its default. An
earlier board revision has the same connections to the FPGA, without the transmit
amplifiers.

There is no input for a reference clock or a PPS signal in this firmware.

## Ethernet

The Ethernet port works at 1 Gbit/s only. The daemon and the module use the normal MTU of
1500. The Ethernet controller could take frames up to about 3980 bytes, but larger frames
have not been validated.

## FPGA pins

This matters only for changes to the FPGA design. The pins are in
`gateware/soc/platforms/plutosky_7020.py`.

I/O banks 34 and 35 run from a 1.8 V supply (VCCO). Bank 34 carries every LVDS pair, so it
is declared `LVDS_25` (2.5 V) and its single-ended pins stay `LVCMOS25`: declaring them
`LVCMOS18` in the same bank fails in Vivado with a conflicting-VCCO error (`BIVC-1`). Bank
35 has only single-ended pins and is declared `LVCMOS18`. The standards of bank 34 are
therefore outside the FPGA's specification for 1.8 V, as they are in the vendor's design.
The daemon's calibration measures the margin of these lines at every start.
