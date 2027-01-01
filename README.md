# plutosky-stream for AD9361

Timestamped I/Q streaming over Gigabit Ethernet for the PlutoSky R1, a Zynq-7020 board
with an AD9361 transceiver. Programs use the board through
[SoapySDR](https://github.com/pothosware/SoapySDR), as a radio with two receivers and two
transmitters.

The project has three parts:

- **The files for the board's SD card:** the FPGA design, a Linux kernel with a patched
  Ethernet driver, and the daemon that controls the radio.
- **A SoapySDR module** for the computer.
- **Tools** to test and measure streams.

It is a fork of
[chrismoos/plutosky-stream](https://github.com/chrismoos/plutosky-stream) for the AD9361
variant of the board.

## Specifications

| Item | Value |
|---|---|
| Channels | 2 receive and 2 transmit, full duplex |
| Sample rate | 16.277 kS/s to 15.36 MS/s per channel, or to 30.72 MS/s on channel 0 alone |
| Both directions at once | `cs12`: 20 MS/s on one channel, 12.5 MS/s on each of two. `bfp8`: every sample rate |
| Frequency | 70 MHz to 6 GHz |
| Bandwidth | 200 kHz to 56 MHz. The analog filter covers 0.4 to 56 MHz on receive and 1.25 to 40 MHz on transmit |
| Samples on the network | `cs12` (12-bit, the default), `cs8` (8-bit), `bfp8` (8-bit with a common exponent for each 16 samples) |
| Time | 64-bit sample counter, receive starts and transmit bursts at a set time |
| Network | Gigabit Ethernet, MTU 1500 |

## Quick start

You need the board, a USB-C cable for its power, a microSD card, a Linux computer with a
Gigabit Ethernet port, and a dummy load or an attenuator for each of the two transmit ports.

1. **Protect the transmit ports.** Fit the dummy loads or attenuators to TX1 and TX2 first.
   The board sends a test tone there each time it starts.
2. **Write the card.** Take the card zip from the newest release on the
   [release page](https://github.com/k-marios/plutosky-stream_ad9361/releases), or
   [build it](#building-the-card-yourself), and put it on the card as
   [docs/install-sd.md](docs/install-sd.md) describes.
3. **Start the board** from the card and connect it to the computer. The board has the
   address `192.168.200.10`. Give the computer's Ethernet port `192.168.200.2` with the
   netmask `255.255.255.0`; the [card guide](docs/install-sd.md#first-start) has the
   commands.
4. **Install the module** on the computer, as [below](#soapysdr-module).
5. **Check that they work together:**

   ```sh
   SoapySDRUtil --find="driver=plutosky"
   plutosky_probe --rate --args=driver=plutosky --rate=2000000
   ```

   The first command lists the board. The second receives for two seconds. Its last line
   starts with `RESULT` and should have `overflows=0` and `errors=0`.

In a program that supports SoapySDR, use the device `driver=plutosky`.
[docs/soapy-usage.md](docs/soapy-usage.md) has a first program and explains sample rates,
gain, transmit and what to do when something does not work. Programs written for UHD, such as
GNU Radio's USRP blocks, can use the board through SoapyUHD:
[docs/uhd.md](docs/uhd.md) describes how.

> **Security:** the board has no access control. Whoever reaches it over the network can
> use its transmitter, and its login is the vendor's, `root` with the password `analog`. A
> password set with `passwd` lasts only until the next start. Keep the board on a network
> that you trust, and read [docs/security.md](docs/security.md).

## SoapySDR module

The module is built from this repository. On Ubuntu 24.04 it needs these packages:

```sh
sudo apt update
sudo apt install git build-essential cmake pkg-config libsoapysdr-dev soapysdr-tools \
    libgrpc++-dev libprotobuf-dev protobuf-compiler protobuf-compiler-grpc
```

Then get the source code, build the module and install it:

```sh
git clone https://github.com/k-marios/plutosky-stream_ad9361.git
cd plutosky-stream_ad9361
cmake -S soapy -B soapy/build -DCMAKE_BUILD_TYPE=Release
cmake --build soapy/build --parallel
sudo cmake --install soapy/build
```

`SoapySDRUtil --info` then shows `plutosky` under "Available factories".

## Building the card yourself

The repository has no built files. [docs/build.md](docs/build.md) says what the build
needs, which is mainly Vivado, LiteX, an ARM cross compiler and Rust, and explains the
steps:

```sh
make bootstrap
make daemon
make bitstream
make kernel
make tools
make firmware
make release
```

The result is the card zip in `build/release/`.

## Tests

`make test` runs the tests of the daemon, the module and the Ethernet driver. No test needs
a board. [tools/README.md](tools/README.md#tests) has the Python tests, and
[gateware/README.md](gateware/README.md) the simulations of the FPGA design.

## Documentation

| Document | Content |
|---|---|
| [SD card](docs/install-sd.md) | Writing the card, first start, address, settings, log |
| [SoapySDR module](docs/soapy-usage.md) | Using the board from a program |
| [Security](docs/security.md) | Who can reach the board, and how to restrict it |
| [Board notes](docs/board.md) | Photo of the board, ports and switches, transmit amplifiers, Ethernet |
| [Building](docs/build.md) | What the build needs, and its steps |
| [Tools](tools/README.md) | Tests and measurements, a stand-in for the board |

[docs/README.md](docs/README.md) lists all documents, with the protocols and the notes for
developers.

## License

Apache-2.0, with the exceptions in [NOTICE](NOTICE), such as the kernel patches, which are
under GPL-2.0. The card's files also contain software of others: Linux, U-Boot, the
vendor's root file system and libraries. NOTICE lists them with their notices and says
where the source code of the GPL parts is.
