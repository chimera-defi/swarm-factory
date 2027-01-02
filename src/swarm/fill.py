"""Queue standing repo work (bug hunt, test gaps, docs drift). Skips ids already queued, taken or done."""
import logging
import os, pathlib, re, subprocess, sys, tempfile, time, types
if __name__ == "__main__" and (src := str(pathlib.Path(__file__).resolve().parents[1])) not in sys.path:
    sys.path.insert(0, src)
from swarm.core import settings
from swarm.core.config import load
from swarm.core.landing.restack import _active_holds
from swarm.core.paths import ROOT, only_installed
CONF = load()
R = CONF["repos"]
DOCS_LANE = (CONF["kinds"].get("docs") or ["any"])[0]
W, PUBLIC, SAFE, PRIVATE, EXTRA = os.path.expanduser(R.get("workspace") or ""), R.get("public") or [], R.get("safe") or [], R.get("private") or [], R.get("extra_private") or []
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
KIND.update(settings.get("fill.kinds", CONF))
# one module pass, queued by ops_loop.supply while a paid plan is under half its month
FOCUS = {"hunt": "Bug hunt for incorrect behaviour", "sec": "Security pass on input validation and permissions"}
SUPPLY = ("{focus} in {path}. Read the module and its callers. Reproduce one real defect, fix it and commit. "
          "If it does not reproduce, say so and change nothing. "
          "Verify by running the tests that cover {path} and name the command. Under one hour, this module only.")
def changed_since(cwd, since, cap=40):
    """Files changed since `since`, newest commit first, unique, capped at ~40; empty when none."""
    r = subprocess.run(["git", "-C", cwd, "log", "--no-merges", f"--since=@{int(since)}", "--name-only", "--format=%x01"], capture_output=True, text=True).stdout
    out, seen = [], set()
    for block in r.split("\x01")[1:]:
        for line in block.splitlines():
            line = line.strip()
            if line and line not in seen:
                seen.add(line); out.append(line)
    return out[:cap]


def repeat_note(cwd, since):
    """A repeat brief names what changed since the previous pass and sends the job to those files, not the whole repo; no changed file: no note (the old text stands)."""
    files = changed_since(cwd, since)
    if not files: return ""
    return "\nChanged since the last pass: " + ", ".join(files) + "\nReview those files, not the whole repo."


def skip_kinds(conf=None): return set(settings.get("fill.skip", CONF if conf is None else conf))
def surge_kinds(conf=None): return list(settings.get("fill.surge", CONF if conf is None else conf))
def surge_max(conf=None): return int(settings.get("fill.surge_max", CONF if conf is None else conf))
def swarm_authors(conf):
    """What the commits of the open lanes carry: the names in their co-author trailers."""
    rows = [L for L in (conf.get("lanes") or {}).values() if L.get("cap")]
    names = {t.split(" <")[0].strip() for L in rows for t in (L.get("trailer"), *(L.get("trailer_by_model") or {}).values()) if t}
    return re.compile(r"(?i)Co-Authored-By: (" + "|".join(map(re.escape, sorted(names))) + r")\s*(<|$)" if names else r"(?!)", re.M)
SWARM = swarm_authors(CONF)
def finished(stem):
    """Mtimes of the finished briefs of this stem (kept in done/, as fresh() counts them)."""
    return [f.stat().st_mtime for f in (ROOT / "done").glob(f"{stem}*.md") if re.fullmatch(re.escape(stem) + r"(-\d{8}|-[rt]\d+)?(-cont)*", f.stem)]


_OUTSIDE_CACHE = {}


def outside_time(cwd, back=None):
    """Committer time of the newest commit whose body is not the swarm's, however old; None when only the swarm committed (cached 5 min per repo)."""
    now = time.time()
    hit = _OUTSIDE_CACHE.get(cwd)
    if hit and now - hit[0] < 300: return hit[1]
    r = subprocess.run(["git", "-C", cwd, "log", "--no-merges", *([] if back is None else [f"--since={back}.days"]), "--format=%x01%ct%x02%B"], capture_output=True, text=True).stdout
    out = None
    for rec in r.split("\x01")[1:]:
        ct, _, body = rec.partition("\x02")
        if not SWARM.search(body): out = float(ct); break
    _OUTSIDE_CACHE[cwd] = (now, out)
    return out


def repeat_window(stem, cwd):
    """Seconds a repeat of stem waits when only the swarm changed the repo: the setting for the first repeat after an outside commit, then 24 h, then weekly, by the finished passes of that kind and repo since the last outside commit. Weekly is the ceiling."""
    ran = finished(stem)
    if not ran: return 0.0
    t_out = outside_time(cwd) or 0
    passes = sum(1 for t in ran if t > t_out)
    base = float(settings.get("fill.swarm_repeat_h", CONF)) * 3600
    steps = (base, 24 * 3600, 7 * 86400)
    if stem.startswith(("hunt-", "sec-")):
        steps = (min(base, 2 * 3600), 12 * 3600, 24 * 3600)   # hunt/sec targets come due again sooner under the floor
    return steps[min(passes, 3) - 1] if passes else base


def fresh(stem, cwd):
    """A sweep repeats at once after a commit from outside the swarm; otherwise it backs off by its finished passes since the last outside commit: fill.swarm_repeat_h, then 24 h, then weekly (the ceiling). No new commit: no repeat, except below the queue floor (SWARM_SWEEP_FLOOR) where an untouched repo repeats once its repeat window passed."""
    ran = finished(stem)
    if not ran: return True
    log = subprocess.run(["git", "-C", cwd, "log", "--no-merges", f"--since=@{int(max(ran))}", "--format=%x01%B"], capture_output=True, text=True).stdout
    bodies = log.split("\x01")[1:]
    if any(not SWARM.search(body) for body in bodies): return True
    aged = time.time() - max(ran) >= repeat_window(stem, cwd)
    if aged and (bool(bodies) or FLOOR): return True   # only the swarm changed it (or nothing did, below the floor): repeat once the window passed
    return False
SWEEP_WINDOW = {"hunt": "1.day", "gaps": "3.days", "audit": "7.days"}   # the change window each brief names itself
def work_exists(kind, cwd):
    """False when the brief says "none changed: stop" for its window and the window is empty; an unreadable repo is not refused."""
    if kind not in SWEEP_WINDOW: return True
    return (p := subprocess.run(["git", "-C", cwd, "log", "-1", "--no-merges", f"--since={SWEEP_WINDOW[kind]}", "--format=%H"], capture_output=True, text=True)).returncode != 0 or bool(p.stdout.strip())
TAIL = ("\nRead the repo's AGENTS.md and CLAUDE.md first. Keep the branch local."
        "\nNo new docs, no reviews, at most one test, small and clean; verify the real thing end to end."
        "\nIf you delete files, delete a literal full path: no *, no $VAR or $(...) as the target."
        "\nEnd with REPORT: what you found, commit shas, the commands that prove it, what is left.\n")
if _more := settings.get("fill.tail", CONF): TAIL += _more.rstrip("\n") + "\n"
ONLY = ROUND = None   # set by main()
DUE = os.environ.get("SWARM_SWEEP_DUE")   # kind:repo keys due on their converging loop; absent = all
FLOOR = os.environ.get("SWARM_SWEEP_FLOOR") == "1"   # below the queue floor a stale sweep repeats once its repeat window passed
FOUND = {x.lower() for x in os.environ.get("SWARM_SWEEP_FOUND", "").split(",") if x}   # kind:repo keys whose last sweep landed: a find resets the loop, so the repeat-count cooldown must not hold them
GEN = re.compile(r"(hunt|gaps|audit|slim|sec|perf|edge|docs2?|lint|cover|supply)-.+-(?:[rt]\d+|\d{8})(-cont)*$|rv\d*-")
def owned():
    """Repos with a running or queued owner (non-sweep) brief; no generic sweep is queued for them."""
    out = set()
    for f in (f for d in ("queue", "taken") for f in (ROOT / d).glob("*.md") if not GEN.match(f.stem)):
        try: out.add(f.read_text().split("\n", 1)[0].split(":", 1)[1].strip())
        except (OSError, IndexError, UnicodeDecodeError): pass
    return out
OWNED = None   # snapshot taken in main() (or by a caller) so queued sweeps do not block later kinds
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


def repo_path(r):
    """A configured repo name joined to the workspace; absolute paths and ~ kept."""
    xp = os.path.expanduser(r)
    return xp if os.path.isabs(xp) else os.path.join(W, xp)


def landing():
    """Repos under landing.auto in the config: their sweeps get auto-merged, so the extra kinds queue on these and nowhere else."""
    a = CONF.get("landing") or {}; raw = a.get("auto") or []
    raw = [r for r, on in raw.items() if on] if isinstance(raw, dict) else raw
    return _norm_paths([repo_path(r) for r in [*raw, *(a.get("pr_only") or [])]])   # PR-only keeps fill; only the local merge is skipped


LANDING = landing()
_h = (CONF.get("landing") or {}).get("hold") or []
if isinstance(_h, list): _h = [os.path.join(os.path.expanduser(W), e) if isinstance(e, str) else e for e in _h]
HOLD = {k for k in _active_holds(_h, time.time()) if isinstance(k, str)}   # repo-wide live holds only: a branch or expired hold never stops fill


def supply_repos(key):
    """Check ownership before scanning and again on the canonical repo of a worktree."""
    site = CONF.get("site") or {}
    owners = {name for names in (site.get("owners") or {}).values() for name in names} - UNOWNED
    excluded = re.compile("|".join([*(site.get("supply_words") or []), *settings.get("fill.skip_words", CONF)]) or r"(?!)", re.I)
    repos = {key(p) for p in LANDING if os.path.basename(p) in owners and os.path.isdir(p)}
    return {r for r in repos if os.path.basename(r) in owners and not excluded.search(os.path.basename(r))
            and r not in HOLD and private_ok("hunt", r)}


def _swarm():
    from swarm import cli   # it loads the whole command; only a brief that is really added needs it
    cli.ROOT = ROOT
    return cli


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


def _model_served(kind, model, tid=None, text=""):
    """True when some lane whose models sit in the pin's family serves this brief, so stamping `model:` pins nothing no lane can claim."""
    from swarm.core.claim import model_served
    return model_served(CONF.get("lanes"), kind, model, tid=tid, text=text)


def add(tid, cwd, lane, text, model=""):
    if os.path.realpath(os.path.normpath(cwd.rstrip("/") or "/")) in HOLD: return _ref("hold", tid)
    if cwd in (OWNED if OWNED is not None else owned()): return _ref("owned", tid)
    if os.path.basename(os.path.normpath(cwd.rstrip("/") or "/")) in UNOWNED: return _ref("unowned", tid)
    kind = tid.split("-")[0]
    if DUE is not None and f"{kind}:{tid[len(kind) + 1:]}" not in set(DUE.split(",")): return _ref("due", tid)
    tid = tid.lower()   # `swarm add` takes lowercase ids only, and repo names may not be
    if kind in skip_kinds(): return _ref("skip", tid)
    if ONLY and kind not in ONLY: return _ref("only", tid)
    if not fresh(tid, cwd) and f"{kind}:{tid[len(kind) + 1:]}".lower() not in FOUND: return _ref("fresh", tid)
    if not private_ok(kind, cwd): return _ref("private", tid)
    if kind not in ("hunt", "sec") and kind in KIND and LANDING and os.path.realpath(cwd) not in LANDING: return _ref("landing", tid)
    if not work_exists(kind, cwd): return _ref("work", tid)
    if active_template(tid): return _ref("active", tid)
    # a due-gated sweep may repeat within a day (3 h step), so it is named by the round
    base = tid
    tid = f"{tid}-{ROUND if DUE is not None else time.strftime('%Y%m%d')}"
    if any((ROOT / d / f"{tid}.md").exists() for d in ("queue", "taken", "done")): return _ref("id", tid)
    note = ""
    if kind.lower() in ("sec", "supply"):
        ran = finished(base)
        if ran: note = repeat_note(cwd, max(ran))
    if model and not _model_served(kind, model, tid, f"{text}{note}{TAIL}"): model = ""   # never stamp a model no eligible lane serves: the pin would sit unclaimed; the queued body (not bare text) is what brief_type reads at claim time
    extra = f"model: {model}\n" if model else ""
    sw, brief = _swarm(), f"cwd: {cwd}\nlane: {settings.effective_lane(lane, CONF)}\n{extra}{text}{note}{TAIL}"
    if sw.dup_of(cwd, sw.header(brief)[1], ROOT, dirs=("queue", "taken")): return _ref("dup", tid)
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / f"{tid}.md"; f.write_text(brief)
        try: sw.cmd_add(types.SimpleNamespace(file=str(f), id=tid)); return 1
        except SystemExit as e: print(f"fill: {tid} not queued: {e.code}", file=sys.stderr); return 0


def _repo_private(cwd):
    """True when cwd is a private repo or an extra_private path: only a privacy-any lane may take it."""
    allowed = _norm_paths((CONF.get("repos") or {}).get("extra_private") or [])
    norm = os.path.normpath(os.path.expanduser(cwd.rstrip("/") or "/"))
    return norm in allowed or os.path.realpath(norm) in allowed or os.path.basename(norm) in PRIVATE


def _lane_takes(kind, cwd, lane):
    """True when this configured lane can take a sweep brief pinned to it: cap above zero, privacy allows the repo, and its tool builds; lane any always qualifies."""
    lanes = CONF.get("lanes") or {}
    if lane == "any" or lane not in lanes: return lane == "any"
    L = lanes.get(lane) or {}
    if int(L.get("cap") or 0) <= 0: return False
    if _repo_private(cwd) and L.get("privacy") != "any": return False
    try:
        from swarm.core import tools
        if not tools.of(L).builds: return False
    except Exception as exc:
        logging.getLogger(__name__).debug("tool check failed: %s", type(exc).__name__)
        from swarm.core.claim import lane_serves_kind
        return lane_serves_kind(L, kind)
    from swarm.core.claim import lane_serves_kind
    return lane_serves_kind(L, kind)


def _pick_lane(kind, cwd, cursor, active):
    """Rotate across lanes that can take this brief, preferring lanes with room under their existing cap; None when no lane can take it."""
    lanes = [n for n in (CONF.get("lanes") or {}) if _lane_takes(kind, cwd, n)]
    if not lanes:
        return "any" if not (CONF.get("lanes") or {}) else None
    room = [n for n in lanes if active.get(n, 0) < int((CONF["lanes"][n] or {}).get("cap") or 0)]
    pool = room or lanes
    start = cursor % len(pool)
    order = pool[start:] + pool[:start]
    return order[0]


def _spread(pairs):
    """Order (kind, repo) pairs so neighbours differ in both repo and kind as far as the sets allow."""
    if not pairs: return []
    repos = list(dict.fromkeys(r for _, r in pairs))
    kinds = list(dict.fromkeys(k for k, _ in pairs))
    have = set(pairs); out = []
    for off in range(max(len(repos), len(kinds))):
        for i, r in enumerate(repos):
            k = kinds[(i + off) % len(kinds)]
            if (k, r) in have and (k, r) not in out: out.append((k, r))
    out += [p for p in pairs if p not in out]
    return out


def _taken_briefs():
    """(stem, text) of every brief in taken/; unreadable files are skipped."""
    try:
        files = list((ROOT / "taken").glob("*.md"))
    except OSError:
        return []
    out = []
    for f in files:
        try: out.append((f.stem, f.read_text()))
        except OSError: continue
    return out


def _active_by_lane():
    """Specific-lane briefs already in taken/, so idle lanes with room are picked before busy ones."""
    out = {}
    for stem, text in _taken_briefs():
        m = re.search(r"(?m)^lane:[ \t]*(\S+)", text)
        if m and m[1] != "any": out[m[1]] = out.get(m[1], 0) + 1
    return out


def _parallel_repo(cwd):
    p = (CONF.get("repos") or {}).get("parallel")
    if p is not True and not isinstance(p, list): return False
    if p is True: return True
    dirs = {os.path.normpath(os.path.expanduser(cwd)), os.path.realpath(cwd)}
    for x in p:
        xp = os.path.expanduser(x)
        xp = xp if os.path.isabs(xp) else os.path.join(W, xp)
        if os.path.normpath(xp) in dirs or os.path.realpath(xp) in dirs: return True
    return False


def _busy_repos():
    """Repos whose existing one-writer repo cap is taken in taken/: a worktree-parallel or shared repo is not capped."""
    shared = {os.path.realpath(os.path.expanduser(x)) for x in ((CONF.get("repos") or {}).get("shared_dirs") or [])}
    out = set()
    for stem, text in _taken_briefs():
        if stem.startswith("rv"): continue
        m = re.search(r"(?m)^cwd:[ \t]*(\S+)", text)
        if not m: continue
        cwd = m[1]
        if cwd in shared or os.path.realpath(cwd) in shared or _parallel_repo(cwd): continue
        if re.search(r"(?im)^(?:parallel:[ \t]*yes|where:[ \t]*(?:sandbox|sandbox-or-local))", text) and re.search(r"(?m)^run:", text): continue
        out.add(cwd)
    return out


def check_args(argv):
    if any(a.startswith("-") for a in argv): raise SystemExit(f"fill.py: arguments are ROUND and KINDS (comma list), not flags: {' '.join(argv)}")


def main(round=None, kinds=None):
    """One fill pass: ROUND names the ids of a due-gated sweep, KINDS (comma list) limits the kinds."""
    global ONLY, OWNED, ROUND
    check_args([a for a in (round, kinds) if a])
    only_installed("fill.py")
    ONLY, ROUND = set(kinds.split(",")) if kinds else None, round
    if unknown := sorted((ONLY or set()) - set(KIND) - {""}): raise SystemExit(f"fill.py: unknown kind {', '.join(unknown)} (kinds: {', '.join(KIND)})")
    OWNED = owned()
    REFUSED.clear(); WHY.clear()
    skip = skip_kinds()
    pub = [(os.path.basename(repo_path(r).rstrip(os.sep)), repo_path(r)) for r in [*PUBLIC, *SAFE]]
    priv = [*((os.path.basename(repo_path(r).rstrip(os.sep)), repo_path(r)) for r in PRIVATE), *((os.path.basename(p), p) for p in EXTRA)]
    pub_pairs = [(k, r, cwd) for r, cwd in pub for k in KIND if k not in skip]
    priv_kinds = [k for k in ("hunt", "gaps", "audit", "slim", "sec", "perf", "edge") if k not in skip]
    priv_pairs = [(k, r, cwd) for r, cwd in priv for k in priv_kinds]
    # spread candidates across repos and kinds; a brief pinned to a lane whose tool takes it reaches lanes that refuse lane:any work
    active = _active_by_lane(); busy = _busy_repos(); n = cursor = 0
    cwds = {(k, r): cwd for k, r, cwd in [*pub_pairs, *priv_pairs]}
    all_pairs = _spread([(k, r) for k, r, _ in pub_pairs]) + _spread([(k, r) for k, r, _ in priv_pairs])
    # repos under their existing writer cap first, so the head of the queue is work an idle lane can take now
    all_pairs = [p for p in all_pairs if cwds[p] not in {os.path.normpath(x) for x in busy}] + [p for p in all_pairs if cwds[p] in {os.path.normpath(x) for x in busy}]
    for k, r in all_pairs:
        cwd = cwds[(k, r)]
        if k == "docs" and DOCS_LANE != "any": lane = DOCS_LANE
        else: lane = _pick_lane(k, cwd, cursor, active)
        if lane is None: continue
        cursor += 1
        if lane != "any" and settings.effective_lane(lane, CONF) != lane: lane = "any"   # an ignored pin runs as lane:any: never stamp its fixed model on lane:any work
        model = ""
        if lane != "any":
            L = (CONF.get("lanes") or {}).get(lane) or {}
            try:
                from swarm.core import tools
                if not tools.of(L).any_model: model = L.get("model") or ""
            except Exception as exc: logging.getLogger(__name__).debug("tool check failed: %s", type(exc).__name__)
        n += add(f"{k}-{r}", cwd, lane, KIND[k], model)
    if n:
        print("queued", n)
    else:
        body = ", ".join(f"{k}={v}" for k, v in sorted(REFUSED.items())) or "none"
        print(f"queued 0; gates refused: {body}")
        for line in refusal_lines(): print(line)


if __name__ == "__main__":
    main(*sys.argv[1:3])
