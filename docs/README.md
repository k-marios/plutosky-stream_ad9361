# Documentation

[The main page](../README.md) has a quick start.

## Using the board

| Document | Content |
|---|---|
| [install-sd.md](install-sd.md) | Writing the SD card, first start, address, settings, log |
| [soapy-usage.md](soapy-usage.md) | The SoapySDR module: first program, rates, gain, transmit, troubleshooting |
| [uhd.md](uhd.md) | Programs written for UHD: installation, gain, streams, differences from a USRP |
| [security.md](security.md) | Who can reach the board, and how to restrict it |
| [board.md](board.md) | Photo of the board, ports and switches, transmit amplifiers, Ethernet |

## Building and testing

| Document | Content |
|---|---|
| [build.md](build.md) | What the build needs, and its steps |
| [tools/README.md](../tools/README.md) | Test and measuring tools, a stand-in for the board, how to run the tests |

## Protocols and interfaces

| Document | Content |
|---|---|
| [control-protocol.md](control-protocol.md) | The daemon's gRPC API, for a client of your own |
| [wire-formats.md](wire-formats.md) | Packets and sample formats on the network |
| [csr-contract.md](csr-contract.md) | FPGA registers that the daemon uses |
| [slot-ioctl.md](slot-ioctl.md) | The Ethernet driver's slot pool |

## Parts of the source code

| Document | Content |
|---|---|
| [daemon/README.md](../daemon/README.md) | The daemon: options, calibration, supervisor |
| [gateware/README.md](../gateware/README.md) | The FPGA design: blocks, clocks, changing registers, simulations |
| [gateware/soc/OPENXC7.md](../gateware/soc/OPENXC7.md) | Building the FPGA design without Vivado, experimental |
| [gateware/soc/cores/ad9361/README.md](../gateware/soc/cores/ad9361/README.md) | Origin and changes of the AD9361 cores |
| [firmware/README.md](../firmware/README.md) | How the card's files are put together |
| [firmware/kernel/README.md](../firmware/kernel/README.md) | Kernel, driver patch and configuration |
| [firmware/boot/README.md](../firmware/boot/README.md) | `BOOT.bin` |
| [daemon/vendor/ad9361-noos/README.md](../daemon/vendor/ad9361-noos/README.md) | Origin and changes of the AD9361 driver |
