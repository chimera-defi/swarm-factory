#!/bin/bash
# Run each job type in jobtypes.list on this host and as a leased job user on the box, then compare
# exit code and test pass/fail counts. Exit 0 same, 1 differs, 2 denied/missing deny list, 3 no free job user.
#   jobparity.sh                      export each repo at HEAD to both ends and compare
#   jobparity.sh --compare HOST BOX   compare two saved "name<TAB>rc<TAB>passed<TAB>failed<TAB>seconds" files
# Routing config: $SWARM_ROUTING, else $CRSS_HOME/routing.json, else ~/.config/crss/routing.json.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
root=$(dirname "$here")
TYPES=${JOBTYPES:-$here/jobtypes.list}

shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }

compare() {
  local name rc passed failed sec bad=0 line
  declare -A H B
  local -a names=()
  while IFS=$'\t' read -r name rc passed failed sec; do
    [[ -z $name ]] && continue
    H[$name]="$rc|$passed|$failed|$sec"; names+=("$name")
  done < "$1"
  while IFS=$'\t' read -r name rc passed failed sec; do
    [[ -z $name || -n ${H[$name]:-} ]] && continue
    names+=("$name")
  done < "$2"
  while IFS=$'\t' read -r name rc passed failed sec; do
    [[ -z $name ]] && continue
    B[$name]="$rc|$passed|$failed|$sec"
  done < "$2"
  printf '%-20s %-32s %-32s %s\n' type host box result
  for name in "${names[@]}"; do
    local h=${H[$name]:-} b=${B[$name]:-} r=same hs=- bs=- hr=0 hp=0 hf=0 hs_=0 br=0 bp=0 bf=0 bs_=0
    if [[ -n $h ]]; then IFS='|' read -r hr hp hf hs_ <<<"$h"; hs="rc=$hr ${hp}/${hf} ${hs_}s"; fi
    if [[ -n $b ]]; then IFS='|' read -r br bp bf bs_ <<<"$b"; bs="rc=$br ${bp}/${bf} ${bs_}s"; fi
    if [[ -z $h || -z $b || $hr != "$br" || $hp != "$bp" || $hf != "$bf" ]]; then r=DIFFERS; bad=1; fi
    printf '%-20s %-32s %-32s %s\n' "$name" "$hs" "$bs" "$r"
  done
  return $bad
}

if [[ ${1:-} == --compare ]]; then
  [[ $# -eq 3 ]] || { echo "usage: jobparity.sh --compare HOST BOX" >&2; exit 2; }
  compare "$2" "$3"; exit
fi

[[ -r $TYPES ]] || { echo "job types list missing: $TYPES" >&2; exit 2; }
routing_path=${SWARM_ROUTING:-${CRSS_HOME:-$HOME/.config/crss}/routing.json}
deny_txt=$(python3 - "$routing_path" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    deny = d["sandbox"]["ssh"]["deny"]
except Exception:
    sys.exit(2)
if not isinstance(deny, list) or not deny or not all(isinstance(x, str) and x.strip() for x in deny):
    sys.exit(2)
for x in deny:
    print(x.strip())
PY
) || { echo "routing deny list missing or unreadable: $routing_path" >&2; exit 2; }
mapfile -t deny_terms <<<"$deny_txt"

tmp=$(mktemp -d)
user=
cleanup() {
  [[ -z $user ]] || "${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl release $user $tok" </dev/null || echo "lease on $user left to expire" >&2
  rm -rf "$tmp"
}
trap cleanup EXIT

# Normalize and deny-check every type before any repo content is exported or sent.
: > "$tmp/types"
while IFS='|' read -r name repo cmd; do
  [[ -z ${name// */} || $name == \#* ]] && continue
  [[ $name == '#'* ]] && continue
  name=${name#"${name%%[![:space:]]*}"}; name=${name%"${name##*[![:space:]]}"}
  repo=${repo#"${repo%%[![:space:]]*}"}; repo=${repo%"${repo##*[![:space:]]}"}
  cmd=${cmd#"${cmd%%[![:space:]]*}"}; cmd=${cmd%"${cmd##*[![:space:]]}"}
  [[ -z $name || -z $repo || -z $cmd ]] && continue
  case $repo in
    '~'/*) repo_path=$HOME/${repo#\~/} ;;
    /*) repo_path=$repo ;;
    *) repo_path=$root/$repo ;;
  esac
  [[ -d $repo_path ]] || { echo "refused: $name repo not found: $repo_path" >&2; exit 2; }
  repo_abs=$(readlink -f "$repo_path")
  git -C "$repo_abs" rev-parse HEAD >/dev/null 2>&1 || { echo "refused: $name not a git repo: $repo_abs" >&2; exit 2; }
  origin=$(git -C "$repo_abs" config --get remote.origin.url 2>/dev/null || true)
  where=$(printf '%s %s' "$repo_abs" "$origin" | tr '[:upper:]' '[:lower:]')
  for term in "${deny_terms[@]}"; do
    tl=$(printf '%s' "$term" | tr '[:upper:]' '[:lower:]')
    if [[ $where == *"$tl"* ]]; then
      echo "refused: $name repo matches sandbox.ssh.deny ($term): $repo_abs" >&2
      exit 2
    fi
  done
  printf '%s\t%s\t%s\n' "$name" "$repo_abs" "$cmd" >> "$tmp/types"
done < "$TYPES"
[[ -s $tmp/types ]] || { echo "no job types in $TYPES" >&2; exit 2; }

. "$here/box.env"
tok=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
for pool in swarm desk; do
  user=$("${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl acquire $pool 900 $tok" </dev/null 2>/dev/null) && break || user=
done
[[ -n $user ]] || { echo "no free job user on $BOX" >&2; exit 3; }

run_cmd() {
  local dir=$1 name=$2 cmd=$3 use_nice=$4 t0 t1 rc out passed failed ms
  cd "$dir" || return 1
  t0=$(date +%s%N)
  set +e
  if [[ $use_nice == 1 ]]; then
    out=$(PYTEST_XDIST_AUTO_NUM_WORKERS=2 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 nice -n 10 bash -c "$cmd" 2>&1)
  else
    out=$(bash -c "$cmd" 2>&1)
  fi
  rc=$?
  passed=$(printf '%s\n' "$out" | grep -oE '[0-9]+ passed' | tail -1 | grep -oE '^[0-9]+')
  failed=$(printf '%s\n' "$out" | grep -oE '[0-9]+ (failed|errors?)' | awk '{s+=$1} END{print s+0}')
  set -e
  passed=${passed:-0}; failed=${failed:-0}
  t1=$(date +%s%N)
  ms=$(( (t1 - t0) / 1000000 ))
  printf '%s\t%s\t%s\t%s\t%d.%03d\n' "$name" "$rc" "$passed" "$failed" "$((ms/1000))" "$((ms%1000))"
}

host_run() {   # tar name cmd
  local tar=$1 name=$2 cmd=$3 d out
  d=$(mktemp -d)
  tar -xf "$tar" -C "$d"
  out=$(run_cmd "$d" "$name" "$cmd" 1) || { rm -rf "$d"; return 1; }
  rm -rf "$d"
  printf '%s\n' "$out"
}

box_run() {   # tar name cmd
  local tar=$1 name=$2 cmd=$3 remote
  remote="d=\$(mktemp -d); trap 'rm -rf \"\$d\"' EXIT; tar -xf - -C \"\$d\" || exit 1; $(declare -f run_cmd); run_cmd \"\$d\" $(shq "$name") $(shq "$cmd") 0"
  "${SSH[@]}" "$user@$BOX" "bash -c $(shq "$remote")" < "$tar"
}

: > "$tmp/host"; : > "$tmp/box"
n=0
while IFS=$'\t' read -r name repo cmd; do
  n=$((n + 1))
  sha=$(git -C "$repo" rev-parse HEAD)
  git -C "$repo" archive --format=tar "$sha" > "$tmp/$n.tar"
  host_run "$tmp/$n.tar" "$name" "$cmd" >> "$tmp/host"
  box_run "$tmp/$n.tar" "$name" "$cmd" >> "$tmp/box"
done < "$tmp/types"
echo "as $user@$BOX, $(date -u +%FT%TZ)"
compare "$tmp/host" "$tmp/box"
