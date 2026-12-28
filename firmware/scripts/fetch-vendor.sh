#!/bin/bash
# Fetch the pinned vendor SD/QSPI images and extract the pieces the firmware
# build needs: the stock ramdisk and the vendor FSBL.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
lock=$root/firmware/upstream.lock
vendor=${VENDOR_DIR:-$root/build/vendor}
mkdir -p "$vendor"

# shellcheck disable=SC1090
. "$lock"
# The lock is shell-compatible assignments above the comments.

fetch() {
    url=$1
    sha=$2
    file=$vendor/$(basename "$url")
    if [ -f "$file" ] && echo "$sha  $file" | sha256sum -c - >/dev/null 2>&1; then
        return 0
    fi
    echo "==> fetching $(basename "$url")"
    curl -fL --retry 3 -o "$file.tmp" "$url"
    echo "$sha  $file.tmp" | sha256sum -c - >/dev/null
    mv "$file.tmp" "$file"
}

fetch "$VENDOR_SD_URL" "$VENDOR_SD_SHA256"
fetch "$VENDOR_QSPI_URL" "$VENDOR_QSPI_SHA256"

echo "==> extracting vendor artifacts"
unzip -q -o "$vendor/$(basename "$VENDOR_SD_URL")" \
    BOOT.bin uramdisk.image.gz -d "$vendor"
unzip -q -o "$vendor/$(basename "$VENDOR_QSPI_URL")" \
    fsbl.elf -d "$vendor"

if [ -n "${VENDOR_UBOOT:-}" ]; then
    cp "$VENDOR_UBOOT" "$vendor/u-boot.elf"
    echo "u-boot.elf from $VENDOR_UBOOT"
else
    echo "==> extracting U-Boot from the vendor BOOT.bin"
    python3 "$root/firmware/scripts/extract-uboot.py" \
        "$vendor/BOOT.bin" "$vendor/u-boot.elf"
fi

echo "vendor files:"
ls -l "$vendor/uramdisk.image.gz" "$vendor/fsbl.elf" "$vendor/u-boot.elf" 2>/dev/null || true
