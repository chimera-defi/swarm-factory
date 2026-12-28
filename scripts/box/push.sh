#!/bin/bash
# From this host: stage the binaries the tool list names (sha256-checked), install them on the box as root, then run the parity check.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
. "$here/env.sh"; box_env; need_manifest
dir=$(mktemp -d); remote=boxprov.$$
cleanup() { rm -rf "$dir"; "${SSH[@]}" "$ADMIN@$BOX" "rm -rf '$remote'" 2>/dev/null || true; }
trap cleanup EXIT
mkdir "$dir/stage"; cp "$here/install_tools.sh" "$dir/"
sha() { sha256sum "$1" | cut -d' ' -f1; }
while IFS='|' read -r name ver method src cmd; do   # what goes to the box has every "-" filled in from this host
  [[ -n $name && $name != '#'* ]] || continue
  split_copy_url
  if [[ $ver == - && $method =~ ^(copy|tree|npm|pip|uv|rust)$ ]]; then
    ver=$(version_of "$cmd"); [[ $ver != missing ]] || { echo "$name: no version on this host" >&2; exit 1; }
  fi
  if [[ $method == tree || ( $method == copy && ( -z $url || $src == - ) ) ]]; then
    bin=$(command -v "$name") || { echo "$name is not on this host" >&2; exit 1; }
    bin=$(readlink -f "$bin"); at=$dir/stage/$name
    if [[ $method == copy ]]; then cp "$bin" "$at"
    else at+=.tar; tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "$(dirname "$(dirname "$bin")")" -cf "$at" .; fi
    got=$(sha "$at")
    [[ $src == - || $src == "$got" ]] || { echo "$name on this host is not the tool list's file" >&2; exit 1; }
    src=$got
  fi
  printf '%s|%s|%s|%s|%s\n' "$name" "$ver" "$method" "$src" "$cmd${url:+|$url}" >> "$dir/tools.manifest"
done < "$MANIFEST"
rsync -az -e "${SSH[*]}" "$dir/" "$ADMIN@$BOX:$remote/"
"${SSH[@]}" "$ADMIN@$BOX" "sudo -n bash \"\$HOME/$remote/install_tools.sh\"" </dev/null
MANIFEST=$MANIFEST "$here/parity.sh"
