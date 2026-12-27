#!/bin/bash
# Compare tool versions on this host and as a job user on the box; exit 1 on any mismatch, 3 if no job user is free.
#   parity.sh                          probe both (leases a free job user, releases it, which wipes it)
#   parity.sh --compare HOST BOX       compare two saved "name<TAB>version" files
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
. "$here/env.sh"

probe_script() {   # one script for both ends, so both are asked the same way
  echo 'cd /'; declare -f pyver version_of
  local name ver method src cmd
  while IFS='|' read -r name ver method src cmd; do   # cmd is last, so it may itself hold pipes
    if [[ $name != '#'* && $method != absent ]]; then printf 'printf "%%s\\t%%s\\n" %q "$(version_of %q)"\n' "$name" "$cmd"; fi
  done < "$MANIFEST"
}

compare() {
  local name ver method src _ h b bad=0
  declare -A H B
  while IFS=$'\t' read -r name ver; do H[$name]=$ver; done < "$1"
  while IFS=$'\t' read -r name ver; do B[$name]=$ver; done < "$2"
  printf '%-20s %-18s %-18s %s\n' tool host box result
  while IFS='|' read -r name ver method src _; do
    if [[ $method == absent ]]; then printf '%-20s %-18s %-18s %s\n' "$name" - - "absent on purpose: $src"; continue; fi
    h=${H[$name]:-missing}; b=${B[$name]:-missing}
    local r=ok
    if [[ $h != "$b" || $h == missing ]]; then r=MISMATCH; [[ $method == warn ]] && r="differs (not failing)"; fi
    [[ $r == MISMATCH ]] && bad=1
    printf '%-20s %-18s %-18s %s\n' "$name" "${h:0:16}" "${b:0:16}" "$r"
  done < <(grep -v '^#' "$MANIFEST")
  return $bad
}

if [[ ${1:-} == --compare ]]; then MANIFEST=${MANIFEST:-$here/tools.manifest}; need_manifest; compare "$2" "$3"; exit; fi

box_env; need_manifest
tmp=$(mktemp -d); user=
trap 'release; rm -rf "$tmp"' EXIT
lease
probe_script > "$tmp/probe.sh"
bash "$tmp/probe.sh" > "$tmp/host"
"${SSH[@]}" "$user@$BOX" 'bash -s' < "$tmp/probe.sh" > "$tmp/box"
echo "as $user, $(date -u +%FT%TZ)"
compare "$tmp/host" "$tmp/box"
