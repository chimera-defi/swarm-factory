# Sourced by push.sh, parity.sh and jobparity.sh.
root=$(dirname "$(dirname "$here")")

# BOX, ADMIN, SSH, POOLS and MANIFEST: from box.env beside this file (see box.env.example), else from the swarm's config.
box_env() {
  local set_manifest=${MANIFEST:-} out
  if [[ -r $here/box.env ]]; then . "$here/box.env"
  else
    out=$(PYTHONPATH=$root/src python3 - <<'PY'
import shlex
from swarm.boxes import ssh
from swarm.core import settings
def line(name, *values, array=False): print(f"{name}=({shlex.join(values)})" if array else f"{name}={shlex.join(values)}")
line("BOX", ssh.host().split("@")[-1]); line("ADMIN", str(ssh.cfg("admin")))
line("SSH", *ssh._ssh_base()[:-1], array=True)
line("POOLS", *settings.get("sandbox.ssh.pools"), array=True)
line("MANIFEST", str(settings.path("sandbox.ssh.tools") or "")); line("LEASE_S", str(int(ssh.cfg("lease_s") or 10800)))
PY
    ) || { echo "cannot read the swarm config" >&2; exit 2; }
    eval "$out"
  fi
  [[ -n ${BOX:-} ]] || { echo "no box: set sandbox.ssh.host in the swarm config, or copy box.env.example to box.env" >&2; exit 2; }
  [[ -n ${POOLS[*]:-} ]] || POOLS=(swarm)
  MANIFEST=${set_manifest:-${MANIFEST:-$here/tools.manifest}}
  LEASE_S=${LEASE_S:-10800}
}

need_manifest() { [[ -r $MANIFEST ]] || { echo "no tool list at $MANIFEST: copy $here/tools.manifest.example and name it in sandbox.ssh.tools" >&2; exit 2; }; }

lease() {   # lease a free job user of any configured pool: sets user and tok
  local pool
  [[ $LEASE_S =~ ^[1-9][0-9]*$ ]] || { echo "invalid lease seconds: $LEASE_S" >&2; exit 2; }
  tok=$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')
  for pool in "${POOLS[@]}"; do
    user=$("${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl acquire $pool $LEASE_S $tok" </dev/null 2>/dev/null) && return || user=
  done
  echo "no free job user on the box" >&2; exit 3
}

release() {
  [[ -z ${user:-} ]] || "${SSH[@]}" "$ADMIN@$BOX" "sudo -n jobctl release $user $tok" </dev/null || echo "lease on $user left to expire" >&2
}

# A manifest row's last column is a command that prints a version, or a sha256 for a file without one.
pyver() { python3 -c 'import sys; from importlib.metadata import version; print(version(sys.argv[1]))' "$1" 2>/dev/null; }
# Only a trailing URL is separate. A version command can contain shell pipes.
split_copy_url() {
  url=
  if [[ $method == copy && $cmd =~ ^(.*)\|((https?|file)://[^|]+)$ ]]; then
    cmd=${BASH_REMATCH[1]}
    url=${BASH_REMATCH[2]}
  fi
}

version_of() {
  local out; out=$(eval "$1" 2>/dev/null </dev/null) || true
  if [[ $out =~ ^[0-9a-f]{64}( |$) ]]; then out=${out:0:64}; else out=$(grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)*' <<<"$out" | head -1) || true; fi
  printf '%s\n' "${out:-missing}"
}
