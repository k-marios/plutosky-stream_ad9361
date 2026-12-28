#!/bin/bash
#
# Build the plutosky-stream kernel: fetch the pinned ADI tree, apply the macb
# slot patch, build zImage and the device tree, and leave both in kernel/out.
#
# Usage: build.sh [clean]
#
# Everything downloaded or generated lives under kernel/build, which is not in
# the repository. Nothing here talks to the board.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
build=$here/build
linux=$build/linux
out=$here/out
ccwrap=$build/ccwrap

# The ADI Linux tree is pinned in upstream.lock, alongside the vendor inputs.
# shellcheck disable=SC1090
. "$here/../upstream.lock"
linux_remote=${LINUX_REMOTE:?upstream.lock does not set LINUX_REMOTE}
linux_sha=${LINUX_SHA:?upstream.lock does not set LINUX_SHA}

jobs=${JOBS:-2}
cross=${CROSS_COMPILE:-arm-linux-gnueabihf-}

export ARCH=arm
# The kernel version string includes the builder and the time of the build. Fixed
# values keep the build host and its time zone out of the shipped image.
export KBUILD_BUILD_USER=${KBUILD_BUILD_USER:-plutosky}
export KBUILD_BUILD_HOST=${KBUILD_BUILD_HOST:-plutosky-stream}
export TZ=UTC
# OpenSSL 4 no longer has the ENGINE functions that a host tool of this kernel
# refers to. This replaces them with stubs, and does nothing on older versions.
export HOSTCFLAGS="${HOSTCFLAGS:-} -DOPENSSL_ENGINE_STUBS"

if [ "${1:-}" = "clean" ]; then
	rm -rf "$build"
	echo "removed $build"
	exit 0
fi

# shellcheck disable=SC1091
. "$here/compiler.sh"
export CROSS_COMPILE=$cross

mkdir -p "$build" "$out"

# A modern arm-linux-gnueabihf-gcc defaults to hard float, which makes the
# kernel's -march=armv7-a probe fall back to armv5t and then reject dmb ish.
# Forcing soft float on the compiler driver keeps the probe honest. The wrapper
# only shadows the compiler, so as, ld and objcopy still come from PATH.
rm -rf "$ccwrap"
mkdir -p "$ccwrap"
cat > "$ccwrap/${cross}gcc" <<EOF
#!/bin/sh
exec "$real_cc" -mfloat-abi=soft "\$@"
EOF
chmod +x "$ccwrap/${cross}gcc"
export PATH=$ccwrap:$PATH

echo "==> fetching linux $linux_sha"
mkdir -p "$linux"
if [ ! -d "$linux/.git" ]; then
	git -C "$linux" init -q
	git -C "$linux" remote add origin "$linux_remote"
fi
if ! git -C "$linux" cat-file -e "$linux_sha^{commit}" 2> /dev/null; then
	git -C "$linux" fetch --depth 1 origin "$linux_sha"
fi

echo "==> resetting the tree to the pin"
# The last build's patches are still applied, and a new pin may change the same
# files.
git -C "$linux" checkout -q -f --detach "$linux_sha"
git -C "$linux" reset -q --hard "$linux_sha"

# Only tracked files come back from the reset, so drop the files the patches
# add before applying them again. Object files stay, which keeps a rebuild
# after an edit to the patch short.
echo "==> applying patches"
shopt -s nullglob
for p in "$here"/patches/*.patch; do
	echo "    $(basename "$p")"
	# grep exits 1 for a patch that adds no files, which pipefail treats as fatal.
	{ grep -A3 '^new file mode' "$p" || true; } | sed -n 's|^+++ b/||p' |
		while read -r f; do rm -f "$linux/$f"; done
	git -C "$linux" apply --whitespace=nowarn "$p"
done
shopt -u nullglob

echo "==> configuring"
cp "$here/board.config" "$linux/.config"
make -C "$linux" olddefconfig > /dev/null

echo "==> building zImage with -j$jobs"
make -C "$linux" -j"$jobs" zImage

echo "==> building the device trees"
build_dtb() {
	rm -f "$out/$2"
	# The vendor tree has many unit_address_vs_reg warnings, which mean nothing.
	dtc -W no-unit_address_vs_reg -I dts -O dtb -o "$out/$2" "$here/dts/$1"
}
build_dtb plutosky-stream.dts devicetree.dtb
build_dtb plutosky-stream-split.dts devicetree-split.dtb

cp "$linux/arch/arm/boot/zImage" "$out/zImage"

echo
echo "zImage                 $(stat -c %s "$out/zImage") bytes -> $out/zImage"
echo "devicetree.dtb         $(stat -c %s "$out/devicetree.dtb") bytes -> $out/devicetree.dtb"
echo "devicetree-split.dtb   $(stat -c %s "$out/devicetree-split.dtb") bytes -> $out/devicetree-split.dtb"
echo
echo "next: make tools, then make firmware (see docs/build.md)"
