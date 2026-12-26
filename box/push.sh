#!/bin/bash
# From this host: stage the sha256-checked binaries, install them on the box as root, then run the parity check.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
. "$here/box.env"
export PATH=$HOME/.local/bin:$HOME/.foundry/bin:$HOME/.npm-global/bin:$PATH
dir=$(mktemp -d); remote=boxprov.$$
cleanup() { rm -rf "$dir"; "${SSH[@]}" "$ADMIN@$BOX" "rm -rf '/home/$ADMIN/$remote'" 2>/dev/null || true; }
trap cleanup EXIT
mkdir "$dir/stage"; cp "$here/install_tools.sh" "$here/tools.manifest" "$dir/"
while IFS='|' read -r name ver method sum _; do
  case $method in
    copy) src=$(readlink -f "$(command -v "$name")"); cp "$src" "$dir/stage/$name"
          [ "$sum" = - ] || echo "$sum  $dir/stage/$name" | sha256sum -c --quiet - || { echo "$name on this host is not the manifest's file" >&2; exit 1; } ;;
    tree) tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "$HOME/.local/share/$name/cli/_versions/$ver" \
            -cf "$dir/stage/$name.tar" bin libexec share distribution
          echo "$sum  $dir/stage/$name.tar" | sha256sum -c --quiet - ;;
  esac
done < <(grep -v '^#' "$here/tools.manifest")
rsync -az -e "${SSH[*]}" "$dir/" "$ADMIN@$BOX:$remote/"
"${SSH[@]}" "$ADMIN@$BOX" "sudo -n bash '/home/$ADMIN/$remote/install_tools.sh'" </dev/null
"$here/parity.sh"
