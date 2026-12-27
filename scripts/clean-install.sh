#!/bin/bash
# Follow docs/AGENT_SETUP.md on a clean machine, from clone to a merged job, with a script as the model; leave nothing behind.
# Here: scripts/clean-install.sh [REPO]     On another machine: ssh HOST bash -s -- [REPO] < scripts/clean-install.sh
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || { echo "clean-install: uv is missing: https://docs.astral.sh/uv/" >&2; exit 2; }
dir=$(mktemp -d); export TMPDIR="$dir" UV_CACHE_DIR="$dir/uv-cache" UV_PYTHON_INSTALL_DIR="$dir/uv-python"; trap 'rm -rf "$dir"' EXIT
git clone -q --depth 1 "${1:-https://github.com/chimera-defi/swarm-factory}" "$dir/swarm"
cd "$dir/swarm"; echo "clean install of $(git log -1 --format='%h %cs') on $(uname -sr)"
CI=1 uv run --frozen pytest -q -p no:cacheprovider tests/test_install.py
