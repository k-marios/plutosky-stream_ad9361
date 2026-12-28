# Sourced by build.sh and tools/build.sh, with the compiler prefix in $cross.
# Sets $real_cc to the full path of the ARM compiler: REAL_CC if it is given,
# or else GCC 11 with that prefix, or else the plain gcc with that prefix. A
# prefix with a directory puts that on PATH, and $cross keeps the rest.
#
# It has to be the full path, because build.sh puts a wrapper named ${cross}gcc
# first on PATH, which would otherwise start itself.
case $cross in
*/*)
	PATH=$(CDPATH= cd -- "${cross%/*}/" && pwd):$PATH
	cross=${cross##*/}
	;;
esac
# Without a prefix, this would be the compiler for the computer itself.
if [ -z "$cross" ]; then
	echo "CROSS_COMPILE has a directory but no prefix after it, see docs/build.md" >&2
	exit 1
fi
if [ -n "${REAL_CC:-}" ]; then
	real_cc=$(type -P "$REAL_CC" || true)
else
	real_cc=$(type -P "${cross}gcc-11" || type -P "${cross}gcc" || true)
fi
if [ -z "$real_cc" ]; then
	echo "no ARM compiler: ${REAL_CC:-${cross}gcc-11 or ${cross}gcc} not found," \
		"see docs/build.md" >&2
	exit 1
fi
real_cc=$(CDPATH= cd -- "$(dirname -- "$real_cc")" && pwd)/${real_cc##*/}
