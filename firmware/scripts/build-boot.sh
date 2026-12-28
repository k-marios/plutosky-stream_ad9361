#!/bin/bash
# Build a Zynq BOOT.bin from vendor FSBL + U-Boot + the bitstream.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
bitstream=${BITSTREAM:?set BITSTREAM to the .bit file}
vendor=${VENDOR_DIR:-$root/build/vendor}
fsbl=${VENDOR_FSBL:-$vendor/fsbl.elf}
uboot=${VENDOR_UBOOT:-$vendor/u-boot.elf}
out=${BOOT_BIN:-$root/build/boot/BOOT.bin}
bootgen=${BOOTGEN:-bootgen}

for f in "$bitstream" "$fsbl" "$uboot"; do
    [ -f "$f" ] || { echo "missing boot input: $f" >&2; exit 1; }
done
if ! command -v "$bootgen" >/dev/null; then
    . "${VIVADO_SETTINGS:-/opt/AMD/2026.2/Vivado/settings64.sh}" >/dev/null 2>&1 || true
fi
command -v "$bootgen" >/dev/null || {
    echo "bootgen not on PATH; source the Vivado/Vitis settings first" >&2
    exit 1
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$root/firmware/boot/bootgen.bif" "$work/bootgen.bif"
cp "$fsbl" "$work/fsbl.elf"
cp "$uboot" "$work/u-boot.elf"
cp "$bitstream" "$work/plutosky_stream.bit"

mkdir -p "$(dirname "$out")"
(
    cd "$work"
    "$bootgen" -image bootgen.bif -arch zynq -o "$out" -w on
)
echo "BOOT.bin -> $out"
sha256sum "$out"
