#!/bin/bash
set -euo pipefail
root=$(cd "$(dirname "$0")/../.." && pwd)
exec "$root/firmware/kernel/tools/build.sh" "$@"
