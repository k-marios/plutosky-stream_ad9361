#!/bin/bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck disable=SC1090
. "$root/firmware/build.conf"
src=$root/build/sd
out=$root/build/release/$SD_NAME
# A failure must not leave the zip of an earlier build.
rm -rf "$out" "$out.zip" "$out.zip.part"
card=(BOOT.bin devicetree.dtb uEnv.txt uImage uramdisk.image.gz)
for f in "${card[@]}"; do
    [ -f "$src/$f" ] || { echo "the card's files are not built, run make firmware: $src/$f" >&2; exit 1; }
done
# These sums are the last thing that make firmware writes.
(cd "$src" && sha256sum --quiet -c SHA256SUMS >&2) ||
    { echo "the card's files are not from one complete build, run make firmware: $src" >&2; exit 1; }
[ -f "$root/build/daemon-licenses.txt" ] ||
    { echo "no licences of the daemon's libraries, run make daemon: $root/build/daemon-licenses.txt" >&2; exit 1; }
mkdir -p "$out"
(cd "$src" && cp "${card[@]}" "$out"/)
{
    cat <<'EOF'
The licences of the files in this folder. This file consists of four files of
the project, one after the other:

NOTICE                      What is in the files, by whom and under which
                            licence, and where the source code is
LICENSE                     Apache License 2.0, for the project's own parts
firmware/kernel/COPYING     GNU General Public License 2, for Linux, U-Boot
                            and other parts that NOTICE names
build/daemon-licenses.txt   The libraries in the daemon and their licences
EOF
    for f in NOTICE LICENSE firmware/kernel/COPYING build/daemon-licenses.txt; do
        printf '\n\n%s\n%s\n%s\n\n' "$(printf '#%.0s' {1..78})" "# $f" "$(printf '#%.0s' {1..78})"
        cat "$root/$f"
    done
} > "$out/LICENSES.txt"
{
    cat "$root/firmware/boot/card-readme.txt"
    if [ -n "${SOURCE_URL:-}" ]; then
        printf '\nThe source code is at %s\n' "$SOURCE_URL"
    fi
    # Without a repository of its own, the tree can be in that of something else.
    if [ -e "$root/.git" ] &&
        commit=$(git -C "$root" describe --always --dirty --abbrev=12 2>/dev/null); then
        printf '\nBuilt from commit %s.\n' "$commit"
    fi
} > "$out/README.txt"
(cd "$out" && sha256sum "${card[@]}" \
    README.txt LICENSES.txt > SHA256SUMS)
( cd "$root/build/release" && python3 -m zipfile -c "$SD_NAME.zip.part" "$SD_NAME" )
mv "$out.zip.part" "$out.zip"
echo "$out.zip"
