#!/bin/bash
# Build the firmware bitstream with LiteX + Vivado.
#
# This is deliberately explicit: Vivado is required; the target arguments are
# below, and their defaults in the gateware source.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)

out_dir=$root/build/gateware
build_dir=${BUILD_DIR:-$out_dir/work}
venv=${LITEX_VENV:-$root/gateware/.venv}
vivado_settings=${VIVADO_SETTINGS:-/opt/AMD/2026.2/Vivado/settings64.sh}
python=${PYTHON:-$venv/bin/python}

[ -x "$python" ] || { echo "no LiteX in $venv, see docs/build.md; LITEX_VENV sets another virtualenv" >&2; exit 1; }
# The build changes directory before it uses this. The link itself has to stay,
# because Python finds the virtualenv through it.
python=$(CDPATH= cd -- "$(dirname "$python")" && pwd)/$(basename "$python")
[ -f "$vivado_settings" ] || { echo "Vivado settings not found: $vivado_settings; VIVADO_SETTINGS sets another path" >&2; exit 1; }

mkdir -p "$out_dir" "$build_dir"
build_dir=$(CDPATH= cd -- "$build_dir" && pwd)
# Elaboration writes a new csr.json long before Vivado has a bitstream to go
# with it, so neither may land in the output directory.
if [ "$build_dir" -ef "$out_dir" ] || [ "$build_dir/gateware" -ef "$out_dir" ]; then
    echo "BUILD_DIR must not write into $out_dir" >&2
    exit 1
fi
bit=$build_dir/gateware/plutosky_stream.bit
timing_report=$build_dir/gateware/plutosky_stream_timing.rpt
skew_report=$build_dir/gateware/plutosky_stream_bus_skew.rpt
constraints=$build_dir/gateware/plutosky_stream.xdc
# So that the last run's results are not taken for this one's.
rm -f "$bit" "$timing_report" "$skew_report"
(
    cd "$root/gateware"
    "$python" -m soc.targets.plutosky_stream --build --no-compile \
        --rx-streams 1 --tx-streams 1 --rx-iddr \
        --output-dir "$build_dir"
)
# shellcheck disable=SC1090
. "$vivado_settings"
(
    cd "$build_dir/gateware"
    vivado -mode batch -source plutosky_stream.tcl -log vivado.log
)

# Vivado writes the bitstream and ends with success even if timing is missed. The
# timing report says that all constraints are met also if registers have no clock,
# and does not cover the skew limits of the clock crossings. Vivado drops a limit
# whose registers it does not find, so all of them have to be in the skew report.
timing_met=1
if ! grep -q '^All user specified timing constraints are met' "$timing_report"; then
    echo "the design does not meet timing, see $timing_report" >&2
    timing_met=0
fi
if grep -E 'checking (no_clock|unconstrained_internal_endpoints) \([1-9]' "$timing_report" >&2; then
    echo "parts of the design are not timed, see $timing_report" >&2
    timing_met=0
fi
skew_limits=$(grep -c '^set_bus_skew' "$constraints" || true)
skew_limits_met=$(grep -c '^Slack (MET)' "$skew_report" || true)
if [ "${skew_limits_met:-0}" = 0 ] || [ "$skew_limits_met" != "$skew_limits" ]; then
    echo "the clock crossings do not meet their skew limits, see $skew_report" >&2
    timing_met=0
fi
if [ "$timing_met" = 0 ]; then
    if [ "${ALLOW_TIMING_FAILURE:-0}" != 1 ]; then
        echo "$out_dir was not updated; ALLOW_TIMING_FAILURE=1 takes such a bitstream" >&2
        exit 1
    fi
    echo "warning: ALLOW_TIMING_FAILURE=1, taking a bitstream that can fail in use" >&2
fi

cp "$bit" "$out_dir/plutosky_stream.bit"
csr_src=
for candidate in "$build_dir/csr.json" "$build_dir/gateware/csr.json"; do
    if [ -f "$candidate" ]; then
        cp "$candidate" "$out_dir/csr.json"
        csr_src=$candidate
        break
    fi
done
echo "bitstream -> $out_dir/plutosky_stream.bit"
if [ -n "$csr_src" ]; then
    echo "csr       -> $out_dir/csr.json"
else
    echo "warning: no csr.json under $build_dir; the register map in build/gateware was not updated" >&2
fi
