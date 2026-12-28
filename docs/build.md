# Building the card's files

The result of the build is a zip with the files for the SD card. The SoapySDR module for
the computer does not need any of this: the [README](../README.md#soapysdr-module) has its
three commands.

## 1. What the build needs

The build runs on Linux and needs about 65 GB of disk space, nearly all of it for Vivado.
The first run downloads the vendor's release and the kernel's source code. On a laptop,
`make bitstream` takes about ten minutes and the first `make kernel` about half an hour.

On Ubuntu 24.04, this installs everything except LiteX, Rust, zig and Vivado:

```sh
sudo apt update
sudo apt install git make python3 python3-venv curl unzip cpio file fakeroot \
    build-essential cmake pkg-config device-tree-compiler bison flex bc libssl-dev \
    gcc-11-arm-linux-gnueabihf libc6-dev-armhf-cross \
    libsoapysdr-dev soapysdr-tools libgrpc++-dev libprotobuf-dev \
    protobuf-compiler protobuf-compiler-grpc
```

On another distribution, install the same tools and libraries under its names.
The rest is the same everywhere:

- **Rust 1.88 or newer**, for the daemon, from <https://rustup.rs>, with the
  board's target and `cargo-zigbuild`:

  ```sh
  rustup target add armv7-unknown-linux-musleabihf
  cargo install --locked cargo-zigbuild
  ```

- **zig**, which `cargo-zigbuild` uses as the compiler and linker, from
  <https://ziglang.org/download/>. Unpack it and put its directory on `PATH`.
  Tested with zig 0.14.0 and `cargo-zigbuild` 0.24.1.
- **LiteX**, for the bitstream, in a virtual environment with Python 3.11 or newer:

  ```sh
  python3 -m venv gateware/.venv
  gateware/.venv/bin/pip install -r gateware/requirements.txt
  ```

- **Vivado 2026.2** with support for Zynq-7000 devices, for the bitstream and
  `BOOT.bin`. AMD's free Basic licence covers the board's XC7Z020. Vivado does not start
  without a licence file, and this one has to be renewed each year. Other versions have
  not been tried. Vivado is expected in `/opt/AMD/2026.2/Vivado`. If it is elsewhere, set
  `VIVADO_SETTINGS` to its `settings64.sh` for `make bitstream` and `make firmware`.

### The ARM compiler

`make kernel` and `make tools` use `arm-linux-gnueabihf-gcc-11`, or
`arm-linux-gnueabihf-gcc` if there is no such version. `CROSS_COMPILE` sets
another prefix and `REAL_CC` another compiler. A distribution without a package
can use the Arm GNU Toolchain for `arm-none-linux-gnueabihf` from
<https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads>. Unpack it
and set the prefix, which starts with the directory of the compiler:

```sh
export CROSS_COMPILE=/path/to/toolchain/bin/arm-none-linux-gnueabihf-
```

The kernel has been built with GCC 11.5 and 13.3. Newer versions have not been
tried with this kernel version.

## 2. The steps

The card's files are based on the vendor's PlutoSDR firmware v0.38. The build adds the
daemon, the bitstream and a patched kernel to it. Run the steps in this order, in the top
directory of the repository. Its path must not have a space in it.

| Step | Needs | Makes |
|---|---|---|
| `make bootstrap` | Internet access | The vendor's files, in `build/vendor/` |
| `make daemon` | Rust, zig | The daemon |
| `make bitstream` | LiteX, Vivado | The FPGA design, in `build/gateware/` |
| `make kernel` | The ARM compiler, Internet access the first time | The kernel, in `firmware/kernel/out/` |
| `make tools` | `make kernel` | `gemslot_test`, a test program for the board |
| `make firmware` | All steps above, Vivado's `bootgen` | The card's files, in `build/sd/` |
| `make release` | `make firmware` | The zip, in `build/release/` |

[install-sd.md](install-sd.md) describes how to put the files on a card. `make plugin`
builds the SoapySDR module for this computer, which the card does not need. `make all`
runs all steps from `make daemon` to `make firmware`, and `make plugin`.

After a change, repeat the step it belongs to, then `make firmware` and `make release`.
`make firmware` runs `make bootstrap` and `make tools` again by itself. `make bitstream`
starts from the beginning each time, and `make kernel` compiles only what has changed.

`make clean` deletes `build/`, `soapy/build` and `daemon/target`, and with them the
bitstream and the vendor's files. `firmware/kernel/build.sh clean` deletes the source code
and the object files of the kernel.

## 3. Notes on the steps

### Vendor files

`make bootstrap` downloads the vendor's release and takes the ramdisk
(`uramdisk.image.gz`), the first-stage boot loader (`fsbl.elf`) and U-Boot from it. To use
another U-Boot, set `VENDOR_UBOOT` for both steps that need it:

```sh
VENDOR_UBOOT=/path/to/u-boot.elf make bootstrap
VENDOR_UBOOT=/path/to/u-boot.elf make firmware
```

### Daemon

The daemon is
`daemon/target/armv7-unknown-linux-musleabihf/release/plutosky-streamd`. The build keeps
the paths of your computer and the symbol table out of it. `make daemon` also writes the
licences of the libraries in the daemon to `build/daemon-licenses.txt`, for the zip.

### Bitstream

`make bitstream` creates `build/gateware/plutosky_stream.bit` and
`build/gateware/csr.json`. The two belong together. They are replaced only after Vivado
has succeeded and its reports show that every register has a clock and that the design
meets timing and the skew limits of the clock crossings. Paths to and from the pins have
no timing constraints.

Otherwise `make bitstream` fails. `ALLOW_TIMING_FAILURE=1` takes such a bitstream with a
warning, for experiments.

Vivado runs in `build/gateware/work`, or in `BUILD_DIR` if that is set, and leaves its
project and reports in the `gateware` directory there. `BUILD_DIR` cannot be
`build/gateware` itself. The LiteX virtual environment is expected in `gateware/.venv`;
`LITEX_VENV` sets another one.

### Kernel

`make kernel` builds `zImage` and the device trees. It compiles with two jobs, which also
suits a computer with little memory. `JOBS=8 make kernel`, for example, uses eight.

### Card and release

`make firmware` adds the daemon, `csr.json` and the settings to the vendor's ramdisk and
builds `BOOT.bin`. `KERNEL_DTB` in `firmware/build.conf` names the device tree that goes on
the card. [security.md](security.md#build-time-options) describes how to set another
password or an SSH key in this step.

`make release` creates `build/release/plutosky-regular.zip`; `SD_NAME` in
`firmware/build.conf` sets the name. The zip has the card's files with `SHA256SUMS`, a
`README.txt` that says how to put them on a card and which commit they were built from, and
`LICENSES.txt` with all licences and notices: `NOTICE`, which says where the source code
of the GPL parts is, the texts of Apache-2.0 and GPL-2.0, and the licences of the
libraries in the daemon.
