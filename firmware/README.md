# Firmware

This directory has everything that puts the card's files together: the Linux kernel, the
changes to the vendor's root filesystem, the boot image and the scripts of the build.
[docs/build.md](../docs/build.md) says what the build needs and has the steps in order.

## Layout

| Path | Content |
|---|---|
| `kernel/` | [Linux kernel](kernel/README.md): configuration, device trees, the patch to the Ethernet driver and its tests |
| `rootfs-overlay/` | Files that are added to the vendor's ramdisk: the init script and `/opt/plutosky/config` |
| `boot/` | [Boot image](boot/README.md), `uEnv.txt` and the text for the zip's `README.txt` |
| `scripts/` | The steps of the build. The `Makefile` in the top directory runs them |
| `upstream.lock` | Addresses and checksums of the vendor's files, and the commit of the kernel |
| `build.conf` | The device tree for the card, the name of the zip and the address of the source code |

What the scripts make goes to `build/` in the top directory, and the kernel to
`firmware/kernel/out/`. Working files are in `firmware/kernel/build/` and in
`firmware/build/`, which holds the unpacked root filesystem with the login that you set.
None of this is committed. `make clean` deletes `build/` but not the directories in
`firmware/`.

## The card's files

`make firmware` writes them to `build/sd/`:

| File | Content |
|---|---|
| `BOOT.bin` | First-stage boot loader (FSBL), bitstream and U-Boot |
| `uEnv.txt` | Settings for U-Boot |
| `uImage` | The kernel |
| `devicetree.dtb` | The device tree |
| `uramdisk.image.gz` | The root filesystem |
| `SHA256SUMS` | Checksums of the files above |

## Inputs

`scripts/fetch-vendor.sh` downloads the vendor's release, checks it against
`upstream.lock` and takes these files from it:

- `uramdisk.image.gz`, the ramdisk that the root filesystem is based on
- `fsbl.elf`, the first-stage boot loader
- `BOOT.bin`, only to take U-Boot from it, because the vendor has no separate file for it.
  `scripts/extract-uboot.py` finds U-Boot by its load address `0x04000000` and writes it to
  `build/vendor/u-boot.elf`, an ELF file that `bootgen` can read.

`VENDOR_UBOOT` sets another U-Boot, as [docs/build.md](../docs/build.md#vendor-files)
describes.

`make firmware` can also take files that were built elsewhere. `BITSTREAM`, `CSR` and
`DAEMON` set the paths of the bitstream, of its `csr.json` and of the daemon. The bitstream
and `csr.json` must be from the same build.
