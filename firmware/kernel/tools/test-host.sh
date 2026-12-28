#!/bin/bash
#
# Run the host-side classifier and slot-ring tests without building the kernel.
#
# The library header comes from the driver patch, so the test always matches
# the code that ships. The real kernel build and tools/gemslot_lib_test are
# still produced by firmware/kernel/build.sh and firmware/kernel/tools/build.sh.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
patch=${PATCH:-$here/../patches/0001-macb-gemslot.patch}
cc=${CC:-cc}
read -r -a extra_cflags <<< "${EXTRA_CFLAGS:-}"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

git -C "$tmp" init -q
git -C "$tmp" apply --include='drivers/net/ethernet/cadence/macb_gemslot_lib.h' "$patch"

"$cc" -Wall -Wextra -O2 "${extra_cflags[@]}" -I "$tmp/drivers/net/ethernet/cadence" \
	-o "$tmp/gemslot_lib_test" "$here/gemslot_lib_test.c"
"$tmp/gemslot_lib_test"
