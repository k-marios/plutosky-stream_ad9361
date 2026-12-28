#!/bin/bash
# Regenerate daemon/tests/fixtures/gateware_csr.json from the release target.
#
# Elaborates the same gateware as build-bitstream.sh, without running Vivado,
# and copies the exported register map over the daemon's contract fixture. The
# SoC's identifier build time is disabled so two runs produce the same file;
# the daemon does not read config_identifier.
#
# The pinned LiteX virtualenv is found through PYTHON or LITEX_VENV, or in
# gateware/.venv or .venv at the repository root.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
python=${PYTHON:-}
if [ -z "$python" ] && [ -n "${LITEX_VENV:-}" ]; then
    python=$LITEX_VENV/bin/python
fi
if [ -z "$python" ]; then
    for candidate in "$root/gateware/.venv/bin/python" "$root/.venv/bin/python"; do
        if [ -x "$candidate" ]; then python=$candidate; break; fi
    done
fi
[ -n "$python" ] && [ -x "$python" ] || {
    echo "set LITEX_VENV or PYTHON to a LiteX virtualenv" >&2
    exit 1
}

python=$(CDPATH= cd -- "$(dirname "$python")" && pwd)/$(basename "$python")

build_dir=${CSR_FIXTURE_BUILD_DIR:-$root/build/csr-fixture}
fixture=$root/daemon/tests/fixtures/gateware_csr.json

mkdir -p "$build_dir"
(
    cd "$root/gateware"
    "$python" -m soc.targets.plutosky_stream --build --no-compile \
        --rx-streams 1 --tx-streams 1 --rx-iddr --no-ident-version \
        --output-dir "$build_dir"
)

csr=
for candidate in "$build_dir/csr.json" "$build_dir/gateware/csr.json"; do
    if [ -f "$candidate" ]; then csr=$candidate; break; fi
done
[ -n "$csr" ] || { echo "csr.json not found under $build_dir" >&2; exit 1; }
grep -q '"ad9361_clock_supervisor_rate"' "$csr" || {
    echo "generated csr.json has no clock supervisor registers" >&2
    exit 1
}
cp "$csr" "$fixture"
echo "csr fixture -> $fixture"
