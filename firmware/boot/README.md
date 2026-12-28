# Boot image

`BOOT.bin` holds the first-stage boot loader (FSBL), the bitstream and U-Boot.
`scripts/build-boot.sh` makes it with `bootgen` from Vivado, as part of `make firmware`.

When the board is switched on, the FSBL loads the bitstream into the FPGA and starts U-Boot.
Linux does not load a bitstream afterwards, so a new one always needs a new `BOOT.bin`.

U-Boot takes the kernel, the device tree and the ramdisk from the card. `uEnv.txt` has its
settings.

`bootgen.bif` names the parts. To make the image by hand, put `fsbl.elf`,
`plutosky_stream.bit` and `u-boot.elf` into one directory with it. The first and the last are
in `build/vendor/` after `make bootstrap`. Then run there:

```sh
source /opt/AMD/2026.2/Vivado/settings64.sh
bootgen -image bootgen.bif -arch zynq -o BOOT.bin -w on
```
