# Boot image

`BOOT.bin` holds the first-stage boot loader (FSBL), the bitstream and U-Boot.
`scripts/build-boot.sh` makes it with `bootgen` from Vivado, as part of `make firmware`.

When the board gets power, the FSBL loads the bitstream into the FPGA and starts U-Boot.
Linux does not load a bitstream afterwards, so a new one always needs a new `BOOT.bin`.

U-Boot takes the kernel, the device tree and the ramdisk from the card. It first reads the
settings saved in the board's flash memory, or uses its built-in ones if there are none, and
then `uEnv.txt` from the card. Another firmware may have left settings in the flash memory
that do not suit this card. `uEnv.txt` therefore sets the names of the card's files and makes
the board start from the ramdisk. It also replaces a command with which some firmware saves
all settings to the flash memory at every start.

`bootgen.bif` names the parts. To make the image by hand, put `fsbl.elf`,
`plutosky_stream.bit` and `u-boot.elf` into one directory with it. The first and the last are
in `build/vendor/` after `make bootstrap`. Then run there:

```sh
source /opt/AMD/2026.2/Vivado/settings64.sh
bootgen -image bootgen.bif -arch zynq -o BOOT.bin -w on
```
