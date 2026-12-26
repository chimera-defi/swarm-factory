#!/bin/bash
# Compare tool versions on this host and as a job user on the box; exit 1 on any mismatch, 3 if no job user is free.
#   parity.sh                          probe both (leases a free job user, releases it, which wipes it)
#   parity.sh --compare HOST BOX       compare two saved "name<TAB>version" files
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
M=${MANIFEST:-$here/tools.manifest}

probe_script() {   # one script for both ends, so both are asked the same way
  cat <<'H'
cd /
pyver() { python3 -c 'import sys; from importlib.metadata import version; print(version(sys.argv[1]))' "$1" 2>/dev/null; }
ver() { local out; out=$(eval "$2" 2>/dev/null </dev/null) || true
  if [[ $1 == crss ]]; then out=${out:0:64}; else out=$(grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)*' <<<"$out" | head -1) || true; fi
  printf '%s\t%s\n' "$1" "${out:-missing}"; }
H
  local name ver method src cmd
  while IFS='|' read -r name ver method src cmd; do   # cmd is last, so it may itself hold pipes
    if [[ $name != '#'* && $method != absent ]]; then printf 'ver %s %q\n' "$name" "$cmd"; fi
  done < "$M"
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
  done < <(grep -v '^#' "$M")
  return $bad
}

if [[ ${1:-} == --compare ]]; then compare "$2" "$3"; exit; fi

. "$here/box.env"
tmp=$(mktemp -d); tok=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n'); user=
cleanup() {
  [[ -z $user ]] || "${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl release $user $tok" </dev/null || echo "lease on $user left to expire" >&2
  rm -rf "$tmp"
}
trap cleanup EXIT
for pool in swarm desk; do
  user=$("${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl acquire $pool 900 $tok" </dev/null 2>/dev/null) && break || user=
done
[[ -n $user ]] || { echo "no free job user on $BOX" >&2; exit 3; }
probe_script > "$tmp/probe.sh"
PATH=$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.cargo/bin:$HOME/.foundry/bin:$PATH bash "$tmp/probe.sh" > "$tmp/host"
"${SSH[@]}" "$user@$BOX" 'bash -s' < "$tmp/probe.sh" > "$tmp/box"
echo "as $user@$BOX, $(date -u +%FT%TZ)"
compare "$tmp/host" "$tmp/box"
