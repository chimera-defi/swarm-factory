#!/bin/bash
# Run as root on the swarm box (push.sh does it) from the directory holding tools.manifest and stage/. Idempotent.
# Installs binaries only: no login, key or config file. Never touches sshd, job homes or running jobs.
set -euo pipefail
umask 022
cd "$(dirname "$0")"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1   # never restart a service under running jobs
export RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# root runs from /usr/local: a tarball unpacked there may have left files owned by a uid the next account would get
/usr/bin/chown -R -h root:root /usr/local
# uv makes its lock 0666: a job could write to it (it survives the wipe) or flock it and stall the next run; uv recreates it
rm -f /opt/uv-tools/.lock
trap 'rm -f /opt/uv-tools/.lock' EXIT

rows() { awk -F'|' -v m="$1" '!/^#/ && $3 == m' tools.manifest; }
check() { echo "$2  $1" | sha256sum -c --quiet -; }

mapfile -t apt < <(rows apt | cut -d'|' -f4)
missing=(); for p in "${apt[@]}"; do dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'ok installed' || missing+=("$p"); done
if [ ${#missing[@]} -gt 0 ]; then apt-get update -q; apt-get install -y -q --no-install-recommends "${missing[@]}"; fi

while IFS='|' read -r name ver _ sum cmd; do
  dst=/opt/boxtools/$name-$ver/$name
  if ! { [ -e "$dst" ] && check "$dst" "$sum"; }; then
    (
      src=stage/$name
      if [[ ! -e $src && $cmd =~ \|((https?|file)://[^|]+)$ ]]; then
        src=$(mktemp)
        trap 'rm -f "$src"' EXIT
        curl -fsSL -o "$src" -- "${BASH_REMATCH[1]}"
      fi
      check "$src" "$sum"
      install -D -m 755 "$src" "$dst"
    )
  fi
  ln -sfn "$dst" "/usr/local/bin/$name"
done < <(rows copy)

while IFS='|' read -r name ver _ sum _; do
  dst=/opt/$name/$ver
  if [ "$(cat "$dst/.sha256" 2>/dev/null)" != "$sum" ]; then
    check "stage/$name.tar" "$sum"
    mkdir -p "$dst"; tar -xf "stage/$name.tar" -C "$dst" --no-same-owner
    chmod -R go+rX,go-w "$dst"; echo "$sum" > "$dst/.sha256"
  fi
  ln -sfn "$dst/bin/$name" "/usr/local/bin/$name"
done < <(rows tree)

while IFS='|' read -r name ver _ pkg _; do
  # a package whose install script was skipped is listed but does not run, so ask the command too
  if npm ls -g --prefix /usr/local --depth=0 "$pkg@$ver" >/dev/null 2>&1 && timeout 60 "$name" --version >/dev/null 2>&1 </dev/null; then continue; fi
  npm install -g --prefix /usr/local --no-audit --no-fund --allow-scripts="$pkg" "$pkg@$ver" </dev/null
done < <(rows npm)

mapfile -t pip < <(rows pip | awk -F'|' '{print $4 "==" $2}')
# --ignore-installed: copies go to /usr/local over the apt ones, which pip cannot uninstall
python3 -c 'import sys; from importlib.metadata import version
sys.exit(any(version(n) != v for n, v in (a.split("==") for a in sys.argv[1:])))' "${pip[@]}" 2>/dev/null \
  || python3 -m pip install -q --break-system-packages --root-user-action=ignore --ignore-installed "${pip[@]}"

while IFS='|' read -r _ ver _ pkg _; do
  uv tool list 2>/dev/null | grep -qx "$pkg v$ver" || uv tool install -q --python /usr/bin/python3 "$pkg==$ver" </dev/null
done < <(rows uv)

field() { awk -F'|' -v n="$1" -v f="$2" '$1 == n {print $f}' tools.manifest; }
v=$(field rustup 2)
if [ -n "$v" ]; then
  arch=$(uname -m)-unknown-linux-gnu
  if ! /opt/cargo/bin/rustup --version 2>/dev/null | grep -q "^rustup $v "; then
    tmp=$(mktemp -d)
    curl -fsS -o "$tmp/rustup-init" "https://static.rust-lang.org/rustup/archive/$v/$arch/rustup-init"
    check "$tmp/rustup-init" "$(field rustup 4)"
    chmod 755 "$tmp/rustup-init"; "$tmp/rustup-init" -y -q --no-modify-path --default-toolchain none
    rm -f "$tmp/rustup-init"; rmdir "$tmp"
  fi
  main=$(field rustc 2); r=/opt/cargo/bin/rustup; extra=()
  IFS=';' read -r parts targets <<<"$(field rustc 4)"
  [ -z "${parts#-}" ] || extra+=(-c "$parts")
  [ -z "$targets" ] || extra+=(-t "$targets")
  "$r" toolchain install --no-self-update --profile minimal "${extra[@]}" "$main"
  while IFS='|' read -r name ver _; do
    case $name in rustc-*) "$r" toolchain install --no-self-update --profile minimal "$ver" ;; esac
  done < <(rows rust)
  "$r" set auto-self-update disable
  "$r" default "$main"
  # a repo pinning "stable" must not try to write the root-owned RUSTUP_HOME
  [ -e "/opt/rustup/toolchains/stable-$arch" ] || ln -s "$main-$arch" "/opt/rustup/toolchains/stable-$arch"
  for b in cargo rustc rustup rustdoc rustfmt cargo-fmt cargo-clippy clippy-driver; do ln -sfn "/opt/cargo/bin/$b" "/usr/local/bin/$b"; done
fi

# read by pam_env for every new session, job users included
for kv in RUSTUP_HOME=/opt/rustup DISABLE_AUTOUPDATER=1; do
  grep -q "^${kv%%=*}=" /etc/environment || echo "$kv" >> /etc/environment
done

# nothing a job user or a later account could write may remain (containerd's own tree is docker's)
chown -R -h root:root /usr/local
rm -f /opt/uv-tools/.lock
bad=$(find /usr/local /opt -path /opt/containerd -prune -o ! -type l \( ! -uid 0 -o -perm -0002 \) -print)
[ -z "$bad" ] || { printf 'not root-owned or world-writable:\n%s\n' "$(head <<<"$bad")" >&2; exit 1; }
echo installed
