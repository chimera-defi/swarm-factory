#!/bin/bash
# Record the README's worked example on a clean install: record.sh OUT.cast MODEL (or MODEL=... in the environment), a model your opencode can use, such as a free one from `opencode models`
# Everything happens in a temporary home, with no keys and nothing from yours. Waits longer than 2 s are shortened in the recording.
set -eu
src=$(cd "$(dirname "$0")/../.." && pwd); out=$(realpath -m "${1:?usage: record.sh OUT.cast MODEL}"); model=${2:-${MODEL:?usage: record.sh OUT.cast MODEL}}
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
home=$tmp/home; mkdir -p "$home/bin" "$home/.config/swarm" "$home/workspace"
exec 3>&1; log() { echo "record: $*" >&3; }

uv=$(command -v uv); ln -s "$uv" "$home/bin/uv"
if oc=$(command -v opencode); then ln -s "$oc" "$home/bin/opencode"
else log "installing opencode"; npm install --silent --prefix "$tmp/npm" opencode-ai >/dev/null; ln -s "$tmp/npm/node_modules/.bin/opencode" "$home/bin/opencode"; fi
if ! systemd-run --user --quiet true 2>/dev/null; then   # a container has no systemd user session: run the job directly
  log "no systemd user session: systemd-run replaced by a direct call"
  printf '%s\n' '#!/bin/sh' 'while [ $# -gt 0 ]; do case "$1" in --unit|-p) shift 2;; -*) shift;; *) break;; esac; done' '[ "$1" = nice ] && shift 3' '[ "$1" = ionice ] && shift 2' 'exec "$@"' > "$home/bin/systemd-run"
  printf '%s\n' '#!/bin/sh' 'exit 0' > "$home/bin/systemctl"; chmod +x "$home/bin/systemd-run" "$home/bin/systemctl"
fi
uv venv -q "$home/.venv"; uv pip install -q --python "$home/.venv/bin/python" pytest asciinema==2.4.0
clean() { env -i HOME="$home" USER=dev TERM=xterm-256color LANG=C.UTF-8 PATH="$home/.venv/bin:$home/bin:$(dirname "$(command -v node || echo /usr/bin/node)"):/usr/local/bin:/usr/bin:/bin" MODEL="$model" "$@"; }

# the code as one commit, and a small project to work on
mkdir "$tmp/swarm-factory"; tar -C "$src" --exclude=.git --exclude=.venv -cf - . | tar -C "$tmp/swarm-factory" -xf -
clean git config --global user.name dev; clean git config --global user.email dev@example.com; clean git config --global init.defaultBranch main; clean git config --global core.pager cat
clean bash -ec "cd '$tmp/swarm-factory'; git init -q; git add -A; git commit -qm 'Swarm Factory'
git init -q ~/workspace/project; cd ~/workspace/project; echo '\"\"\"Small text helpers.\"\"\"' > text_utils.py; touch conftest.py; printf '__pycache__/\n.pytest_cache/\n' > .gitignore; git add -A; git commit -qm init"
clean python - "$tmp/swarm-factory/examples/routing.example.json" <<'E'
import json, os, sys
c = json.load(open(sys.argv[1])); c["lanes"]["local"].update(model=os.environ["MODEL"], gateway="opencode", cost="free")
c["landing"] = {"auto": ["~/workspace/project"], "tests": {"project": "python3 -m pytest -q"}}
c["schedule"].update(load_stop=1e9, load_resume=1e9); c.setdefault("tuning", {})["max_attempts"] = 1   # one try per brief
json.dump(c, open(os.path.expanduser("~/.config/swarm/routing.json"), "w"), indent=1)
E

cat > "$tmp/scene.sh" <<'E'
trap 'kill %1 2>/dev/null' EXIT
say() { printf '\n\033[2m# %s\033[0m\n' "$*"; sleep 1; }
run() { printf '\033[1;32m$\033[0m %s\n' "$*"; sleep 0.6; eval "$*"; }
cd ~
say "install"
run "git clone -q $SRC swarm && cd swarm"
run "./swarm deploy HEAD"
say "one job in a text file"
sed "s#/absolute/path/to/project#$HOME/workspace/project#" examples/slugify/slugify.md > slugify.md
run "cat slugify.md"
run "current/swarm add slugify.md 2>&1 | tail -1"
say "start the runner; it gives the job to a model"
run "current/swarm run > runner.log 2>&1 &"
run "current/swarm wait slugify --timeout 420"
grep -q $'slugify\tok' STATUS.tsv || exit 1
say "a second model run reviews the diff"
for i in $(seq 90); do grep -q rv-slugify STATUS.tsv && break; sleep 2; done   # the review is queued within a minute or two
run "current/swarm wait rv-slugify --timeout 420"
run "current/swarm status slugify"
say "rebase, test, merge"
run "current/swarm train | cut -c1-110"
run "git -C ~/workspace/project log --oneline --graph"
run "cat ~/workspace/project/text_utils.py"
sleep 2
E
clean env SRC="$tmp/swarm-factory" timeout 1000 asciinema rec -q --overwrite -i 2 --cols 110 --rows 32 -c "bash $tmp/scene.sh" "$tmp/raw.cast" < /dev/null || log "recording ended with an error"
sed "s#$home#/srv/dev#g; s#$tmp#/srv#g" "$tmp/raw.cast" > "$out"
log "model $model"; log "result rows:"; cat "$home/swarm/STATUS.tsv" >&3 || true
log "tail of the model's own logs:"; tail -n 12 "$home"/swarm/out/*slugify*.log >&3 || true
if grep -q "Merge lane/slugify-swarm" "$out"; then log "merged: yes"; else log "merged: no"; fi
