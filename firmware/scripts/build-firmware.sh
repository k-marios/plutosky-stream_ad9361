#!/bin/bash
# Assemble a complete SD-card firmware set.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck disable=SC1090
. "$root/firmware/build.conf"

out=$root/build
sd=$out/sd
mkdir -p "$sd"
"$root/firmware/scripts/fetch-vendor.sh"

daemon=${DAEMON:-$root/daemon/target/armv7-unknown-linux-musleabihf/release/plutosky-streamd}
bitstream=${BITSTREAM:-$root/build/gateware/plutosky_stream.bit}
csr=${CSR:-$root/build/gateware/csr.json}
[ -f "$daemon" ] || { echo "daemon not built, run make daemon: $daemon" >&2; exit 1; }
[ -f "$bitstream" ] || { echo "bitstream not built, run make bitstream: $bitstream" >&2; exit 1; }
[ -f "$csr" ] || { echo "csr.json not found, run make bitstream: $csr" >&2; exit 1; }

"$root/firmware/scripts/build-tools.sh"
VENDOR_RAMDISK=$out/vendor/uramdisk.image.gz \
    "$root/firmware/scripts/build-rootfs.sh" "$daemon" "$csr"

BITSTREAM="$bitstream" BOOT_BIN="$out/boot/BOOT.bin" \
    "$root/firmware/scripts/build-boot.sh"
"$root/firmware/scripts/make-sd.sh" \
    "$root/firmware/kernel/out/zImage" \
    "$root/firmware/kernel/out/$KERNEL_DTB" \
    "$out/out/rootfs.cpio.gz" \
    "$sd" \
    "$out/boot/BOOT.bin"

echo "firmware set -> $sd"
