#!/usr/bin/env python3
"""Queue standing repo work (bug hunt, test gaps, docs drift). Skips ids already queued, taken or done."""
import importlib.machinery, importlib.util, os, pathlib, re, subprocess, sys, tempfile, time, types
from swarm_paths import CODE, ROOT, only_installed
from routing import load
from swarm.core.landing.restack import _active_holds
CONF = load()
R = CONF["repos"]
DOCS_LANE = (CONF["kinds"].get("docs") or ["any"])[0]
W, PUBLIC, SAFE, PRIVATE = R["workspace"], R["public"], R["safe"], R["private"]
UNOWNED = set(R.get("unowned") or [])
KIND = {
    "hunt": "Bug hunt: take the single file with the most changes in the last day (git log --since=1.day --name-only; none changed: stop and report none). Find one real bug in it, reproduce it, fix it, commit. Report only what you reproduced. ONE module only, under 20 minutes. Run only the test file your diff touches, never the whole suite. Commit each fix at once.",
    "gaps": "Gaps: of the files changed in the last 3 days (git log --since=3.days), take the one touching money, deletes, parsing or concurrency (none: stop and report none). Find what is actually broken in it, fix it, commit. ONE module only, under 20 minutes. Run only the test file your diff touches, never the whole suite. Commit each fix at once.",
    "docs": "Docs drift: check the commands, paths, flags and claims in README, AGENTS.md, CLAUDE.md and SKILL files against the code; fix what is wrong, commit.",
    "audit": "Audit: take the one module changed in the last 7 days that handles money, deletes, auth, parsing or concurrency (none changed: stop and report none; no sweep of old code). Reproduce one defect (a quick script is enough), fix it, commit. ONE module only, under 20 minutes. Run only the test file your diff touches, never the whole suite. Commit each fix at once.",
    "sec": "Security pass: read the code that handles secrets, files, shell commands, network input and permissions. Reproduce each real flaw, fix it, commit; add a test only when it is not obvious. Report only what you reproduced.",
    "perf": "Perf pass: find the slowest hot path (startup, loops over files or rows, repeated subprocess or network calls), measure it before and after, keep behaviour, commit with the numbers.",
    "edge": "Edge cases: feed the main entry points empty, huge, malformed and concurrent input; error paths and retries; exit codes. Reproduce each failure, fix it, commit; a test only if the fix is not obvious.",
    "lint": "Lint pass: run the repo's linters and type checks (shellcheck, ruff, mypy, eslint, tsc, cargo clippy: whatever it already uses), fix real warnings in the files with the most of them, keep tests green, commit small steps.",
    "cover": "Coverage pass: measure which functions and branches have no test (use the repo's own runner or coverage tool), write tests for the five most important uncovered ones, fix the bugs they expose, commit.",
    "docs2": "Docs pass: make the README and AGENTS.md match what the code does today: commands run as written, paths exist, examples work. Fix what is wrong, add the one missing quickstart step a new user needs, commit.",
    "slim": "Slim: find dead code, duplicate logic and oversized files. Remove or merge only what the tests and a search for callers prove safe, keeping behaviour. Commit small steps; report lines removed.",
}
# one module pass, queued by ops_loop.supply while a paid plan is under half its month
FOCUS = {"hunt": "Bug hunt for incorrect behaviour", "sec": "Security pass on input validation and permissions"}
SUPPLY = ("{focus} in {path}. Read the module and its callers. Reproduce one real defect, fix it and commit. "
          "If it does not reproduce, say so and change nothing. "
          "Verify by running the tests that cover {path} and name the command. Under one hour, this module only.")
DEFAULT_SKIP = set(KIND) - {"hunt", "sec"}   # 12-17: only the two kinds that need a reproduced defect; the rest mostly made work for reviewers
DEFAULT_SURGE = ["lint", "cover", "docs2", "edge", "perf", "slim"]
def fill_cfg(conf=None): return (conf if conf is not None else CONF).get("fill") or {}
def skip_kinds(conf=None): return set(fill_cfg(conf).get("skip", DEFAULT_SKIP))
def surge_kinds(conf=None): return list(fill_cfg(conf).get("surge", DEFAULT_SURGE))
def surge_max(conf=None): return int(fill_cfg(conf).get("surge_max", 6))
SWARM = re.compile(r"Co-Authored-By: (DeepSeek|SubQ|Devin|Grok|Hy4|MiMo|Claude Haiku|Fireworks|INTELLECT-4|Particle-1)")
def fresh(stem, cwd):
    """A sweep repeats at once after a commit from outside the swarm, and after fill.swarm_repeat_h hours when only the swarm committed. No new commit: no repeat."""
    ran = [f.stat().st_mtime for f in (ROOT / "done").glob(f"{stem}*.md") if re.fullmatch(re.escape(stem) + r"(-\d{8}|-[rt]\d+)?(-cont)*", f.stem)]
    if not ran: return True
    log = subprocess.run(["git", "-C", cwd, "log", "--no-merges", f"--since=@{int(max(ran))}", "--format=%x01%B"], capture_output=True, text=True).stdout
    bodies = log.split("\x01")[1:]
    return any(not SWARM.search(body) for body in bodies) or (bool(bodies) and time.time() - max(ran) >= float(fill_cfg().get("swarm_repeat_h", 6)) * 3600)
SWEEP_WINDOW = {"hunt": "1.day", "gaps": "3.days", "audit": "7.days"}   # the change window each brief names itself
def work_exists(kind, cwd):
    """False when the brief says "none changed: stop" for its window and the window is empty; an unreadable repo is not refused."""
    if kind not in SWEEP_WINDOW: return True
    return (p := subprocess.run(["git", "-C", cwd, "log", "-1", "--no-merges", f"--since={SWEEP_WINDOW[kind]}", "--format=%H"], capture_output=True, text=True)).returncode != 0 or bool(p.stdout.strip())
TAIL = ("\nRead the repo's AGENTS.md and CLAUDE.md first. Keep the branch local."
        "\nNo new docs, no reviews, at most one test, small and clean; verify the real thing end to end."
        "\nIf you delete files, delete a literal full path: no *, no $VAR or $(...) as the target."
        "\nEnd with REPORT: what you found, commit shas, the commands that prove it, what is left.\n")
ONLY = None   # set from argv in __main__: an importer keeps its own arguments
DUE = os.environ.get("SWARM_SWEEP_DUE")   # kind:repo keys due on their converging loop; absent = all
GEN = re.compile(r"(hunt|gaps|audit|slim|sec|perf|edge|docs2?|lint|cover|supply)-.+-(?:[rt]\d+|\d{8})(-cont)*$|rv\d*-")
def owned():
    """Repos with a running or queued owner (non-sweep) brief; no generic sweep is queued for them."""
    out = set()
    for f in (f for d in ("queue", "taken") for f in (ROOT / d).glob("*.md") if not GEN.match(f.stem)):
        try: out.add(f.read_text().split("\n", 1)[0].split(":", 1)[1].strip())
        except Exception: pass
    return out
OWNED = None   # snapshot taken in __main__ (or by a caller) so queued sweeps do not block later kinds
def _norm_paths(paths):
    out = set()
    for p in paths:
        p = os.path.expanduser(p); out.update((os.path.normpath(p), os.path.realpath(p)))
    return out


def private_ok(kind, cwd):
    """hunt and sec never queue on a repos.private repo or repos.extra_private path unless the scan lanes include a privacy-any lane (run.take() keeps other lanes off private repos)."""
    if kind not in ("hunt", "sec"): return True
    allowed = _norm_paths((CONF.get("repos") or {}).get("extra_private") or [])
    norm = os.path.normpath(os.path.expanduser(cwd.rstrip("/") or "/"))
    if not (norm in allowed or os.path.realpath(norm) in allowed) and os.path.basename(norm) not in PRIVATE: return True
    return any(CONF["lanes"].get(l, {}).get("privacy") == "any" for l in CONF["kinds"].get("scan", []))


def landing():
    """Repos under routing.json landing.auto: their sweeps get auto-merged, so the extra kinds queue on these and nowhere else."""
    a = CONF.get("landing") or {}; raw = a.get("auto") or []
    raw = [r for r, on in raw.items() if on] if isinstance(raw, dict) else raw
    return _norm_paths([r if os.path.isabs(r) else W + r for r in [*raw, *(a.get("pr_only") or [])]])   # PR-only keeps fill; only the local merge is skipped


LANDING = landing()
_h = (CONF.get("landing") or {}).get("hold") or []
if isinstance(_h, list): _h = [os.path.join(os.path.expanduser(W), e) if isinstance(e, str) else e for e in _h]
HOLD = {k for k in _active_holds(_h, time.time()) if isinstance(k, str)}   # repo-wide live holds only: a branch or expired hold never stops fill


def supply_repos(key):
    """Check ownership before scanning and again on the canonical repo of a worktree."""
    site = CONF.get("site") or {}
    owners = {name for names in (site.get("owners") or {}).values() for name in names} - UNOWNED
    excluded = re.compile("|".join(["execution", *(site.get("supply_words") or [])]), re.I)
    repos = {key(p) for p in LANDING if os.path.basename(p) in owners and os.path.isdir(p)}
    return {r for r in repos if os.path.basename(r) in owners and not excluded.search(os.path.basename(r))
            and r not in HOLD and private_ok("hunt", r)}


def _swarm():
    name = "fill_swarm"
    if (m := sys.modules.get(name)) is None:
        ld = importlib.machinery.SourceFileLoader(name, str(CODE / "swarm"))
        m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld)); sys.modules[name] = m; ld.exec_module(m)
    m.ROOT = ROOT
    return m


def active_template(tid):
    """True when a brief with this template's id stem is already queued or taken, under any date or round suffix."""
    rx = re.compile(re.escape(tid) + r"(?:-\d{8}|-[rt]\d+)?(?:-cont)*")
    return any(rx.fullmatch(f.stem) for d in ("queue", "taken") for f in (ROOT / d).glob("*.md"))


REFUSED = {}
WHY = []   # one "tid: gate" per refused candidate in this run; only the first REFUSED_LINES are logged


def _ref(gate, tid):
    REFUSED[gate] = REFUSED.get(gate, 0) + 1
    WHY.append(f"{tid}: {gate}")
    return 0


REFUSED_LINES = 20


def refusal_lines(): return [f"refused {w}" for w in WHY[:REFUSED_LINES]]


def add(tid, cwd, lane, text):
    if os.path.realpath(os.path.normpath(cwd.rstrip("/") or "/")) in HOLD: return _ref("hold", tid)
    if cwd in (OWNED if OWNED is not None else owned()): return _ref("owned", tid)
    if os.path.basename(os.path.normpath(cwd.rstrip("/") or "/")) in UNOWNED: return _ref("unowned", tid)
    kind = tid.split("-")[0]
    if DUE is not None and f"{kind}:{tid[len(kind) + 1:]}" not in set(DUE.split(",")): return _ref("due", tid)
    tid = tid.lower()   # `swarm add` takes lowercase ids only, and repo names may not be
    if kind in skip_kinds(): return _ref("skip", tid)
    if ONLY and kind not in ONLY: return _ref("only", tid)
    if not fresh(tid, cwd): return _ref("fresh", tid)
    if not private_ok(kind, cwd): return _ref("private", tid)
    if kind not in ("hunt", "sec") and kind in KIND and LANDING and os.path.realpath(cwd) not in LANDING: return _ref("landing", tid)
    if not work_exists(kind, cwd): return _ref("work", tid)
    if active_template(tid): return _ref("active", tid)
    # a due-gated sweep may repeat within a day (3 h step), so it is named by the round
    tid = f"{tid}-{sys.argv[1] if DUE is not None else time.strftime('%Y%m%d')}"
    if any((ROOT / d / f"{tid}.md").exists() for d in ("queue", "taken", "done")): return _ref("id", tid)
    sw, brief = _swarm(), f"cwd: {cwd}\nlane: {lane}\n{text}{TAIL}"
    if sw.dup_of(cwd, sw.header(brief)[1], ROOT, dirs=("queue", "taken")): return _ref("dup", tid)
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / f"{tid}.md"; f.write_text(brief)
        try: sw.cmd_add(types.SimpleNamespace(file=str(f), id=tid)); return 1
        except SystemExit as e: print(f"fill: {tid} not queued: {e.code}", file=sys.stderr); return 0


def check_args(argv):
    if any(a.startswith("-") for a in argv): raise SystemExit(f"fill.py: arguments are ROUND and KINDS (comma list), not flags: {' '.join(argv)}")


if __name__ == "__main__":
    check_args(sys.argv[1:])
    only_installed("fill.py")
    ONLY = set(sys.argv[2].split(",")) if len(sys.argv) > 2 else None
    OWNED = owned()
    REFUSED.clear(); WHY.clear()
    rf = load().get("refill") or {}
    if rf.get("refill_below") is not None and sum(not f.name.startswith("supply-") for f in (ROOT / "queue").glob("*.md")) >= rf["refill_below"]:
        cand = sum(1 for r in PUBLIC for k in KIND if k not in skip_kinds()) + sum(len(["hunt", "gaps", "audit", "slim", "sec", "perf", "edge"]) for _ in [*PRIVATE, *(R.get("extra_private") or [])])
        print(f"queued 0: queue not below refill_below; gates refused: refill_below={cand}")
        for line in [f"refused {k}-{r}: refill_below" for r in PUBLIC for k in KIND if k not in skip_kinds()][:REFUSED_LINES]: print(line)
        raise SystemExit(0)
    n = sum(add(f"{k}-{r}", W + r, DOCS_LANE if k == "docs" else "any", KIND[k]) for r in PUBLIC for k in KIND if k not in skip_kinds())
    for paths in ([(r, W + r) for r in PRIVATE], [(os.path.basename(p), p) for p in R["extra_private"]]):
        for r, cwd in paths:
            n += sum(add(f"{k}-{r}", cwd, "any", KIND[k]) for k in ("hunt", "gaps", "audit", "slim", "sec", "perf", "edge"))
    if n:
        print("queued", n)
    else:
        body = ", ".join(f"{k}={v}" for k, v in sorted(REFUSED.items())) or "none"
        print(f"queued 0; gates refused: {body}")
        for line in refusal_lines(): print(line)
