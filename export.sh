#!/bin/bash
# Build the public export from main into OUT (allowlist only); refuse secrets and private names; never push.
set -euo pipefail
out=${1:-}
[[ -n $out ]] || { echo "usage: $0 OUTDIR" >&2; exit 2; }
repo=${SWARM_EXPORT_REPO:-$(cd "$(dirname "$(readlink -f "$0")")" && pwd)}
ref=${SWARM_EXPORT_REF:-main}
command -v gitleaks >/dev/null || { echo "export: gitleaks not found: refusing" >&2; exit 1; }
if [[ -e $out && -n $(ls -A "$out" 2>/dev/null || true) ]]; then
  echo "export: output directory is not empty: $out" >&2; exit 2
fi
mkdir -p "$out"
files=()
while IFS= read -r -d '' p; do
  if [[ $p != */* && $p == *.md && $p != README.md ]]; then
    continue   # private: root *.md files other than README.md
  fi
  case "$p" in
    docs/*|examples/*|skills/*|src/*|tests/*) files+=("$p");;
    box/install_tools.sh|box/jobparity.sh|box/jobtypes.list|\
    box/mirror_sync.py|box/parity.sh|box/push.sh|box/tools.manifest) files+=("$p");;
    reports/*|align_1222/*|work/*|DUE.tsv|night_sweep.sh|lever_974.py|\
    box/box.env|box/mirror.list|box/mirror.ignore|box/LAND_SPLIT.md|box/samepaths.sh|box/samepaths_install.sh) ;;   # private: reports, alignment notes, operator ledger/sweep, host box address/key/paths/repo list/home hook
    LICENSE|README.md|.gitignore|.python-version|frames.json|media_prices.tsv|pyproject.toml|uv.lock|\
    swarm|swarm-land|export.sh|sync_public.py|swarm_cli.py|run.py|feed.py|fill.py|routing.py|\
    ops_loop.py|land_ready.py|land_share.py|merge_train.py|archive_land.py|sandbox_ssh.py|test_sandbox_ssh.py|swarm_paths.py|\
    test_box_jobparity.py|test_box_parity.py)
      files+=("$p");;
    *) echo "export: tracked path is neither exported nor on the private list: $p" >&2; exit 1;;
  esac
done < <(git -C "$repo" ls-tree -r -z --name-only "$ref")
(( ${#files[@]} )) || { echo "export: nothing matched the allowlist" >&2; exit 1; }
git -C "$repo" archive --format=tar "$ref" -- "${files[@]}" | tar -xf - -C "$out"
rm -f "$out/tests/test_reviewer_numbers.py"   # reads USING.md, which stays private
rm -f "$out/tests/test_rule3_backfill.py"  # reads DUE.tsv, which stays private
rm -f "$out/tests/test_night_sweep.py"   # night_sweep.sh is one operator's own ledger sweep
rm -f "$out/tests/test_land_rate_kind.py"   # loads reports/land_rate_1222.py, a private one-off report script that stays out
rm -f "$out/tests/test_typerank_784.py"   # loads reports/typerank_784.py, a private one-off report script that stays out
rm -f "$out/tests/test_no_conflict_markers.py"   # checks REQUIREMENTS.md, which stays private
rm -f "$out/tests/test_lever_974.py"   # loads lever_974.py, a private one-off report script that stays out
[[ ! -f $out/.gitignore ]] || sed -i '/^!\/INTERNALS\.md$/d' "$out/.gitignore"

report=$(mktemp)
trap 'rm -f "$report"' EXIT
set +e
gitleaks detect --no-git --source "$out" --report-format json --report-path "$report" --redact >/dev/null 2>&1
rc=$?
set -e
if (( rc > 1 )) || [[ ! -s $report && $rc -ne 0 ]]; then
  echo "export: gitleaks failed (exit $rc)" >&2; exit 1
fi
python3 - "$report" "$out" "$rc" <<'PY'
import json, os, pathlib, sys
report, out, rc = sys.argv[1], os.path.realpath(sys.argv[2]), int(sys.argv[3])
try:
    findings = json.loads(pathlib.Path(report).read_text() or "[]")
except (OSError, ValueError):
    print("export: gitleaks report is unreadable or malformed", file=sys.stderr)
    sys.exit(1)
if not isinstance(findings, list):
    print("export: gitleaks report has an unexpected shape", file=sys.stderr)
    sys.exit(1)
if rc == 1 and not findings:
    print("export: gitleaks reported leaks but its report is empty", file=sys.stderr)
    sys.exit(1)
bad = []
for f in findings:
    if not isinstance(f, dict):
        print("export: gitleaks report has an unexpected shape", file=sys.stderr)
        sys.exit(1)
    p = pathlib.Path(f.get("File") or "")
    if not p.is_absolute():
        p = pathlib.Path(out) / p
    rel = os.path.relpath(os.path.realpath(p), out).replace(os.sep, "/")
    if rel == "tests" or rel.startswith("tests/"):
        continue
    bad.append((rel, f.get("StartLine") or 0, f.get("RuleID") or "gitleaks"))
if bad:
    for rel, line, rule in bad:
        print(f"export: gitleaks finding outside tests/: {rel}:{line} {rule}", file=sys.stderr)
    sys.exit(1)
PY

python3 - "$out" <<'PY'
import json, os, pathlib, pwd, re, sys
out = pathlib.Path(sys.argv[1])
routing = os.environ.get("SWARM_ROUTING") or os.path.join(
    os.path.expanduser(os.environ.get("CRSS_HOME", "~/.config/crss")), "routing.json")
try:
    cfg = json.loads(pathlib.Path(routing).expanduser().read_text())
except (OSError, ValueError):
    cfg = {}
site = cfg.get("site") if isinstance(cfg, dict) and isinstance(cfg.get("site"), dict) else {}

homes = set()
raw_paths = [os.path.expanduser("~"), os.environ.get("HOME", "")]
for key in ("workspace_roots", "routing_docs"):
    raw_paths += [str(x) for x in (site.get(key) or [])]
for key in ("bus", "opencode_key", "token_usage", "priv_reports", "rulings", "repeats", "dup_lint", "weekly_limit"):
    if site.get(key):
        raw_paths.append(str(site[key]))
for p in raw_paths:
    p = os.path.expanduser(str(p))
    m = re.match(r"^(/(?:home|Users)/[^/\s]+|/jobs/[^/\s]+/home)(?:/|$)", p)
    if m:
        homes.add(m.group(1))
    elif p.startswith("/"):
        homes.add(p.rstrip("/"))

homes = {h for h in homes if len(h) >= 4 and h not in ("/", "/tmp", "/root")}
users = set()
for h in homes:
    m = re.match(r"^/home/([^/]+)$", h)
    if m:
        users.add(m.group(1))
for u in (os.environ.get("USER"),):
    if u:
        users.add(u)
try:
    users.add(pwd.getpwuid(os.getuid()).pw_name)
except KeyError:
    pass
generic = {"agents", "user", "root", "swarm", "home"}
users = {u for u in users if len(u) >= 3 and u not in generic and not re.fullmatch(r"job\d+", u)}
users |= set((os.environ.get("SWARM_EXPORT_PRIVATE_NAMES") or "").split())

desks = set()
for k, v in (site.get("desks") or {}).items():
    desks |= {str(k), str(v), f"{k}-desk", f"{v}-desk"}
for owner in list((site.get("owners") or {}).keys()) + list(site.get("base_owners") or []) + list(site.get("first_jobs") or []):
    desks |= {str(owner), f"{owner}-desk"}
desks = {d for d in desks if len(d) >= 3}

checks = []
for h in sorted(homes):
    checks.append(("private name (home path)", h, False))
for u in sorted(users):
    checks.append(("private name (installation user)", u, True))
for d in sorted(desks):
    checks.append(("private name (desk name)", d, True))

def contains(text, name, word):
    if not word:
        return name.lower() in text.lower()
    return re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-])", text, re.I) is not None

email = re.compile(r"[\w.%+-]{2,}@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")
link = re.compile(r"\]\(([^)\s#?]+)")
bad = []
for p in sorted(out.rglob("*")):
    rel = p.relative_to(out).as_posix()
    text = None
    if p.is_symlink():
        text = os.readlink(p)
    elif p.is_file():
        data = p.read_bytes()
        if b"\0" not in data[:8192]:
            text = data.decode("utf-8", "ignore")
    for i, t in enumerate((text or "").splitlines(), 1):
        bad += [(rel, i, "home path", m) for m in re.findall(r"/home/[\w.-]+|~/\.sessions/[\w.-]+|(?:HOME|Path\.home\(\))\s*/\s*[\"']\.sessions/[\w.-]+|(?:HOME|Path\.home\(\))\s*/\s*[\"'][\w.-]*agent-host-chat-control|" + r"\.sessions/" + "launcher-ledger", t)]
        bad += [(rel, i, "email", m) for m in email.findall(t) if "example" not in m and "noreply" not in m]
        if rel == "README.md" or rel.startswith("docs/") and rel.endswith(".md"):
            bad += [(rel, i, "dead link", m) for m in link.findall(t) if not re.match(r"[a-z]+:|//", m) and not (p.parent / m).exists()]
    for kind, name, word in checks:
        line = 0
        if contains(rel, name, word):
            pass
        elif text is not None and contains(text, name, word):
            line = next((i for i, t in enumerate(text.splitlines(), 1) if contains(t, name, word)), 0)
        else:
            continue
        bad.append((rel, line, kind, name))
if bad:
    seen = set()
    for rel, line, kind, name in bad:
        key = (rel, kind, name)
        if key in seen:
            continue
        seen.add(key)
        print(f"export: {kind} in {rel}:{line}: {name}", file=sys.stderr)
    sys.exit(1)
PY
