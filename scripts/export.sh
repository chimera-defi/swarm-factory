#!/bin/bash
# Build the public export of SWARM_EXPORT_REF (main) into OUTDIR; refuse secrets and private values; never push. The rules are in export_guard.py.
set -euo pipefail
here=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
PYTHONPATH=$here/src exec python3 -P -m swarm.addons.export_guard "$@"
