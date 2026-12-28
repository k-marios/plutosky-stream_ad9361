#!/bin/bash
#
# Build rootfs.cpio.gz from the vendor PlutoSDR ramdisk.
#
# Takes the vendor image apart, drops in /opt/plutosky and its init script,
# takes the iiod autostart out of the USB gadget setup, and repacks. Dropbear,
# the USB gadget and the vendor network scripts are left as they are, so SSH
# over USB and over Ethernet both keep working.
#
# Usage:
#   VENDOR_RAMDISK=<uramdisk.image.gz> [ROOT_PASSWORD_HASH=<crypt hash>] \
#       [SSH_AUTHORIZED_KEYS=<file>] build-rootfs.sh [path/to/daemon] [path/to/csr.json]
#
# VENDOR_RAMDISK is the stock PlutoSDR ramdisk from the board's SD card.
#
# ROOT_PASSWORD_HASH replaces root's password hash in /etc/shadow. Pass a
# SHA-256 or SHA-512 crypt string, as printed by `openssl passwd -5` or
# `openssl passwd -6`; only the crypt alphabet [./0-9A-Za-z$=] is accepted
# after the $5$ or $6$ prefix. SSH_AUTHORIZED_KEYS installs the named file as
# /root/.ssh/authorized_keys (directory mode 700, file mode 600). With
# SSH_AUTHORIZED_KEYS and no ROOT_PASSWORD_HASH, root's password is locked so
# SSH accepts only the authorized keys. Without either option the vendor
# default root login is left unchanged.
#
# csr.json is the register map of the bitstream the card will load. The daemon
# refuses to start without one, so pass the map from the same build directory
# as the BOOT.bin.
#
# The daemon is built separately with `make daemon`. Without one, the ramdisk
# still boots and the init script reports it.
#
# Set ROOTFS_VALIDATE_ONLY=1 to check the inputs and exit before unpacking the
# ramdisk; the tests use this so they do not need a full vendor image.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
firmware_dir=$(cd "$here/.." && pwd)
kernel_dir=$firmware_dir/kernel
build=$firmware_dir/build/ramdisk
out=$(cd "$firmware_dir/.." && pwd)/build/out
overlay=$firmware_dir/rootfs-overlay

vendor_image=${VENDOR_RAMDISK:-}
root_password_hash=${ROOT_PASSWORD_HASH:-}
authorized_keys=${SSH_AUTHORIZED_KEYS:-}
daemon=${1:-}
csr_json=${2:-}

if [ -z "$vendor_image" ] || [ ! -f "$vendor_image" ]; then
	echo "no vendor ramdisk, run make bootstrap, or set VENDOR_RAMDISK to an uramdisk.image.gz" >&2
	exit 1
fi

# Empty is what a failed command leaves, such as openssl when the two passwords
# that it asks for differ. The image would keep the vendor's password.
for name in ROOT_PASSWORD_HASH SSH_AUTHORIZED_KEYS; do
	if [ -n "${!name+set}" ] && [ -z "${!name}" ]; then
		echo "$name is empty; unset it to keep the vendor's root login" >&2
		exit 1
	fi
done

if [ -n "$root_password_hash" ]; then
	# A crypt(3) hash is the $5$ or $6$ prefix followed by the crypt base64
	# alphabet, field separators and the = of a rounds parameter. Reject
	# anything else here: the hash is later passed to awk -v, which would
	# interpret a backslash as an escape.
	root_password_hash_re='^[$][56][$][./0-9A-Za-z$=]+$'
	if [[ ! "$root_password_hash" =~ $root_password_hash_re ]]; then
		echo 'ROOT_PASSWORD_HASH must be a SHA-256 or SHA-512 crypt hash' \
			'(openssl passwd -5 or -6); after $5$ or $6$ use only' \
			'[./0-9A-Za-z$=]' >&2
		exit 1
	fi
fi

if [ -n "$authorized_keys" ]; then
	if [ ! -f "$authorized_keys" ]; then
		echo "SSH_AUTHORIZED_KEYS not found at $authorized_keys" >&2
		exit 1
	fi
	# Keep key-only builds from retaining the vendor password.
	root_password_hash=${root_password_hash:-!}
fi

if [ -n "$daemon" ] && [ ! -f "$daemon" ]; then
	echo "daemon not found at $daemon" >&2
	exit 1
fi

if [ "${ROOTFS_VALIDATE_ONLY:-0}" = 1 ]; then
	echo "build-rootfs.sh: inputs are valid"
	exit 0
fi

# Unpack, edit and repack all happen in one fakeroot session. Ownership and the
# /dev/console device node only exist in that session's records, so splitting
# the work across two of them loses them.
if ! command -v fakeroot > /dev/null; then
	echo "fakeroot is required so the repacked archive keeps root ownership" >&2
	exit 1
fi

rm -rf "$build"
mkdir -p "$build" "$out"

authorized_keys_copy=
if [ -n "$authorized_keys" ]; then
	cp "$authorized_keys" "$build/authorized_keys"
	authorized_keys_copy=$build/authorized_keys
fi

# u-boot legacy image header, ahead of the gzip cpio.
dd if="$vendor_image" of="$build/vendor.cpio.gz" bs=64 skip=1 status=none

cat > "$build/inner.sh" <<'INNER'
set -eu

build=$1
overlay=$2
tools=$3
daemon=$4
archive=$5
csr_json=$6
root_password_hash=$7
authorized_keys=$8

root=$build/root
mkdir -p "$root"

echo "==> unpacking"
(cd "$root" && gzip -dc "$build/vendor.cpio.gz" | cpio -idm --quiet)

echo "==> installing /opt/plutosky"
cp -a "$overlay/." "$root/"
chown -R 0:0 "$root/opt/plutosky" "$root/etc/init.d/S99plutosky"
# The copy gives the directories the modes they have in the checkout, which
# depend on the umask it was made with.
chmod 755 "$root/etc" "$root/etc/init.d" "$root/etc/init.d/S99plutosky" \
	"$root/opt" "$root/opt/plutosky"
chmod 644 "$root/opt/plutosky/config"

if [ -n "$daemon" ]; then
	install -m 755 -o 0 -g 0 "$daemon" "$root/opt/plutosky/daemon"
	echo "    daemon from $daemon"
else
	echo "    no daemon given, the init script starts without one"
fi

if [ -n "$csr_json" ]; then
	install -m 644 -o 0 -g 0 "$csr_json" "$root/opt/plutosky/csr.json"
	echo "    csr.json from $csr_json"
else
	echo "    no csr.json given, the daemon will not start without one" >&2
fi

if [ -f "$tools/gemslot_test" ]; then
	install -m 755 -o 0 -g 0 "$tools/gemslot_test" "$root/opt/plutosky/"
	echo "    gemslot_test installed"
else
	echo "    gemslot_test not built, run firmware/kernel/tools/build.sh (or make tools) first" >&2
fi

if [ -n "$root_password_hash" ]; then
	if ! grep -q '^root:' "$root/etc/shadow"; then
		echo "/etc/shadow has no root entry" >&2
		exit 1
	fi
	awk -F: -v OFS=: -v hash="$root_password_hash" '
		$1 == "root" { $2 = hash }
		{ print }
	' "$root/etc/shadow" > "$root/etc/shadow.new"
	chown 0:0 "$root/etc/shadow.new"
	chmod 600 "$root/etc/shadow.new"
	mv "$root/etc/shadow.new" "$root/etc/shadow"
	if [ "$root_password_hash" = "!" ]; then
		echo "    root password locked (authorized keys only)"
	else
		echo "    root password hash set"
	fi
fi

if [ -n "$authorized_keys" ]; then
	install -d -m 700 -o 0 -g 0 "$root/root/.ssh"
	install -m 600 -o 0 -g 0 "$authorized_keys" "$root/root/.ssh/authorized_keys"
	echo "    authorized_keys installed"
fi

# The PL has no ADI converter cores, so iiod has nothing to serve. Leave
# the rest of the gadget alone, but the ffs.iio_ffs function has to leave the
# configuration with iiod: iiod owns those FunctionFS endpoints, and binding
# the UDC with an unserved function fails, which takes USB networking with it.
echo "==> disabling the vendor iiod autostart"
udc=$root/etc/init.d/S23udc
disable() {
	if ! grep -q "$1" "$udc"; then
		echo "S23udc has no line matching '$1', the vendor image changed" >&2
		exit 1
	fi
	sed -i "\\#$1#s#^#\\#plutosky disabled: #" "$udc"
}
disable "ln -s \$GADGET/functions/ffs.iio_ffs"
disable "mkdir -p /dev/iio_ffs"
disable "mount iio_ffs -t functionfs"
disable "start-stop-daemon -S -b -q -m -p /var/run/iiod.pid"
disable "start-stop-daemon -K -q -p /var/run/iiod.pid"
disable "rm \$GADGET/configs/c.1/ffs.iio_ffs"
# sed -i rewrites the file, so put the init script mode and owner back.
chown 0:0 "$udc"
chmod 755 "$udc"

echo "==> repacking"
chown 0:0 "$root"
chmod 755 "$root"
(cd "$root" && find . | cpio -o -H newc --quiet | gzip -9) > "$archive"
INNER

fakeroot bash "$build/inner.sh" "$build" "$overlay" \
	"$kernel_dir/build/tools" "$daemon" "$out/rootfs.cpio.gz" "$csr_json" \
	"$root_password_hash" "$authorized_keys_copy"

echo
echo "rootfs.cpio.gz  $(stat -c %s "$out/rootfs.cpio.gz") bytes -> $out/rootfs.cpio.gz"

if [ -z "$root_password_hash" ]; then
	echo "note: root SSH login still uses the vendor default password; see docs/security.md" >&2
fi
