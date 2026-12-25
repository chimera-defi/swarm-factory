"""Intake, backfill, surge, requeue, supply and ask reconciliation duties for the ops loop.

Every runtime hook (paths, subprocess helpers, sibling duties, flat modules) arrives
in `env`. Sibling duties that tests monkeypatch (add_brief, backfill, standing_fill, surge, requeue, supply, reconcile,
edit_ledger, close_row) are called as `env.<name>(...)`.
"""
import hashlib, json, os, pathlib, re, sqlite3, subprocess, sys, tempfile, time

from swarm.core import config as _config, brief as _brief, history as _history, task as _task
from swarm.core.paths import CHAIN
from swarm.core.landing import proof as _proof, state as _landing_state

GATED = re.compile(r"\b(place (an? )?orders?|credentials?|api keys?|sign[- ]?in|log ?in|EXECUTION_APPROVED\w*|top ?up|porkbun|dns|wallet)\b", re.I)
RECEIPT = re.compile(r"RECEIPT:\s*(sha|bus|hash|keys|swarm)|\bmerged [0-9a-f]{7}|\bPR ?\d+ merged|\bCLOSED\b|\bDROPPED\b")
CHECKABLE = re.compile(r"test|check|fixture|pytest|assert", re.I)
LOOP_STEPS_H = (3, 6, 12, 24, 48, 96, 168, 720)   # frequent to monthly: each empty round doubles the gap
LOOP_START = 0
QUOTA_LANES = ("omp", "vercel", "opendesign", "commandcode", "prime", "primepaid")
SURGE_LOAD = 8.0
SUPPLY_SRC = re.compile(r"\.(py|sh|[cm]?[jt]sx?|rs|go|sol)$")
SUPPLY_SKIP = re.compile(r"(^|/)(tests?|__tests__|spec|vendor|node_modules|third_party|dist|build|generated|fixtures|research[^/]*|studies|desk/lanes|artifacts|archive|examples|docs|results|evidence|legacy|data|paper_lines|sld|bench/(problems|agentic))/|(^|/)test_|[._-](test|spec)\.|\.min\."
                         r"|(^|[/_-])(research|study|studies)([/_.-]|$)"
                         r"|broker|order|trad(e|ing)|wallet|holdout|credential|secret|ibkr|execut|strateg|sizing|mev|scalp|alpha|sharpe|optimiz|fills|gateway|(^|/)scripts/run_|(^|[/_-])(bus|exits?)([/_.-]|$)", re.I)   # trading code and bus infrastructure
# repos that are retired, or mix in (or are) research and trading code: only the site.supply_only paths get a pass; (?!) matches nothing
# first lines that mark a copied or generated file (a bare SPDX line does not: our own contracts carry it)
SUPPLY_VENDOR_HEAD = r"copyright \(c\)|@license|sha256 of the original|vendored (from|unchanged)|@generated|do not edit"
SUPPLY_DAYS, SUPPLY_OPEN, SUPPLY_DRY, SUPPLY_JUDGE_S = 14, 6, 3, 24 * 3600   # age since queued (a rename keeps the mtime), so queue wait counts
RUNNERS = re.compile(r"`((?:uv run|pytest|python3 -m pytest|sh test|bash test|npm test|npm run test|cargo test|go test)[^`;&|<>$()]*)`")

def base(tid):
    """The job id without its -cont, -retry and -rq suffixes."""
    return CHAIN.sub("", tid or "")


BOX_GROUP_BLOCK = ("session", "media", "after", "where", "run", "paths", "env", "worktree", "branch",
                   "model", "variant", "speed", "tier", "consumes", "scratch", "keep")


def box_project_key(cwd, private=False, git=None):
    """Grouping key for box work: the repo top-level (or cwd outside git) plus its privacy class."""
    top = git(cwd, "rev-parse", "--show-toplevel") if git else ""
    return os.path.realpath(top or cwd), bool(private)


def box_groupable_options(opts):
    """Plain model briefs can share a sequenced box; custom sandboxes, sessions, media, order and path contracts cannot."""
    return not any((opts or {}).get(k) for k in BOX_GROUP_BLOCK)


def _hdr(text):
    """Parsed header dict from a brief's text."""
    return _brief.parse_headers(text)[0]


def _stems(root, dirs=("queue", "taken"), pat="*.md"):
    """Brief file stems across the named queue directories."""
    return {p.stem for d in dirs for p in (root / d).glob(pat)}


def _landed_set(env, strip_swarm=False):
    """Branch names from LANDED without the lane/ prefix (and optionally without -swarm)."""
    xs = (x.removeprefix("lane/") for x in env.read(env.landed_file(env.ROOT)).split())
    return {x.removesuffix("-swarm") if strip_swarm else x for x in xs}


def _asks_cells(text):
    """Stripped pipe-table cell lists from ASKS.md markdown rows."""
    for line in text.splitlines():
        if line.startswith("|"):
            yield [x.strip() for x in line.strip().strip("|").split("|")]


# ---- shared: open rows of ASKS.md and FLEET_TASKS.md
def asks_closed(*, env):
    """Ids ASKS.md (the live ledger) already shows CLOSED: a stale ASKS_OPEN.json row must not queue work."""
    return {c[0] for c in _asks_cells(env.read(env.LEDGER / "ASKS.md")) if len(c) >= 6 and c[5].startswith("CLOSED")}


def open_rows(*, env):
    """(id, title, check, whole line) for every open row in both ledgers."""
    closed = env.asks_closed()
    for r in env.jload(env.LEDGER / "ASKS_OPEN.json", []):
        c = r["cells"]
        if r.get("open_status") and len(c) >= 6 and str(c[0]) not in closed:
            m = re.search(r"(?:RECEIPT owed|RECEIPT:|receipt =|closes (?:on|when))\s*(.+)", " ".join(c[5:]), re.I)
            yield c[0], c[2], m[1] if m else "", " | ".join(c)
    for line in env.read(env.LEDGER / "FLEET_TASKS.md").splitlines():
        c = [x.strip() for x in line.split(" | ")]
        if line.startswith("- [ ] ") and len(c) >= 5:
            yield c[0][6:].strip(), c[2], c[4], line


def repo_of(text, *, env):
    """The git repo a row is about, from a path or repo/file it names; None when it names none."""
    cands = [pathlib.Path(p.replace("~", str(env.HOME), 1)) for p in re.findall(r"(?:~|" + re.escape(str(env.HOME)) + r")/[\w./-]+", text)]
    cands += [env.WS / p for p in re.findall(r"(?<![\w/.~-])[\w-]+/[\w./-]+\.\w+", text)]
    for p in cands:
        while not p.is_dir() and p != p.parent: p = p.parent
        top = env.git(p, "rev-parse", "--show-toplevel") if p not in (env.WS, env.HOME) else ""
        if top and pathlib.Path(top) != env.HOME: return top
    return None


def bounded(rid, title, check, line, *, env):
    """(repo, None) when the row can be a brief, else (None, why)."""
    if RECEIPT.search(line): return None, "has receipt"
    if GATED.search(title + " " + check): return None, "gated"
    if not CHECKABLE.search(check): return None, "no runnable check"
    repo = env.repo_of(check + " " + title)
    if repo and os.path.basename(str(repo).rstrip("/")) in unowned(env.sw.load()): return None, "unowned repo"
    return (repo, None) if repo else (None, "no repo")


def brief_text(repo, rid, title, check, *, env):
    text = (f"cwd: {repo}\nlane: any\nOpen task {rid}: {title[:600]}\nDone when this check passes, run end to end inside your worktree "
            f"(replace any cd to the main checkout with the worktree): {check[:400]}\nRead AGENTS.md and CLAUDE.md first. Commit on the branch; keep it local."
            "\nIf it is already done or cannot be reproduced, say so and commit nothing.\n" + env.QUALITY + "Last line: REPORT: sha, the check command and its result.\n")
    return text.encode()[:1500].decode(errors="ignore")


def seen(bid, landed, repo, *, env):
    """A brief for this row is queued, running, landed, waiting on its branch, or ran in the last 6 h."""
    if _stems(env.ROOT, ("queue", "taken"), bid + "-*.md") or bid + "-" in landed: return True
    if any(time.time() - f.stat().st_mtime < 6 * 3600 for f in (env.ROOT / "done").glob(bid + "-*.md")): return True
    return bool(env.git(repo, "branch", "--list", f"lane/{bid}*", "--no-merged", "HEAD"))


def loop_key(*parts):
    return ":".join(str(p) for p in parts)


def loop_due(st, key, outcome=None, now=None, detail=None):
    """Next due time for one loop (epoch): find -> 3 h, empty -> one step out, pending/error keep the step.
    The step, outcome and (for a find) what landed live in ops_state.json['loops'][key]. A pending run is never due again."""
    now = time.time() if now is None else now
    rec = st.setdefault("loops", {}).setdefault(key, {"step": LOOP_START, "last": 0, "outcome": ""})
    rec.setdefault("step", LOOP_START); rec.setdefault("last", 0)
    step = max(0, min(int(rec["step"]), len(LOOP_STEPS_H) - 1))
    if outcome is not None:
        if outcome == "find":
            step = rec["step"] = 0
            rec["reset_by"] = detail or rec.get("reset_by") or ""
        elif outcome == "empty":
            step = rec["step"] = min(len(LOOP_STEPS_H) - 1, step + 1)
        rec["outcome"] = outcome
        rec["interval_h"] = LOOP_STEPS_H[step]
        if outcome != "pending": rec["last"] = now
    else:
        rec.setdefault("interval_h", LOOP_STEPS_H[step])
    return float("inf") if rec.get("outcome") == "pending" else rec["last"] + LOOP_STEPS_H[step] * 3600


def loop_outcome(st, ids, now=None, *, env):
    """(find|empty|pending|error, landed id) for one run's brief ids: landed proof is a find, a live or written-unmerged
    branch is pending, a no-change/dropped/brief failure is empty, a provider/requeue failure keeps the step."""
    ids = [i for i in dict.fromkeys(ids or []) if i]
    if not ids: return None, None
    landed = _landed_set(env)
    tried = st.get("tried") or {}
    def hit(i): return tried.get(i) == "landed" or any(x == i or x.startswith(i + "-") for x in landed)
    won = next((i for i in ids if hit(i)), None)
    if won: return "find", won
    try: rows = {r[2]: r for r in env.sw.status_rows(7 * 24) if len(r) > 3 and r[2]}
    except Exception: rows = {}
    live = _stems(env.ROOT)
    err = False
    for i in ids:
        if i in live: return "pending", None
        r = rows.get(i)
        if not r: continue   # gone from queue/taken with no STATUS: a stale id, not evidence
        state, detail = r[3], " ".join(r[4:])
        if state in ("ok", "noop", "no_work"):
            if "no-change" not in detail and "commits=0" not in detail: return "pending", None
        elif state in ("dropped", "skipped"): continue
        elif state.startswith("fail") or state in ("outage", "quota", "stop", "stopped", "requeue"):
            if re.search(r"provider|rate.?limit|quota|outage|requeue|rc=-(9|15)|stream|timeout", f"{state} {detail}", re.I): err = True
        else: return "pending", None
    return ("error" if err else "empty"), None


def add_brief(bid, text, *, env):
    if env.DRY: return True
    R = env.sw.load()
    cwd = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t\r]*$", text)
    if not bid.startswith("rv") and cwd and unowned(R) & set(pathlib.Path(cwd[1]).parts): return False   # no work on code with no live owner; a review may still run
    text = env.routing.redact(text, R)   # a self-improve/backfill brief is written from operator text: never carry a literal key/token
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / f"{bid}.md"; f.write_text(text)
        ok = env.swarm("add", str(f))[0] == 0
        if ok: env._queued.append(bid)
        return ok


def model_loop(st, name, body, now=None, *, env):
    """Run a model-calling duty on the converging loop schedule (3 h to 30 d); no new run while its last run is undecided."""
    now = time.time() if now is None else now
    key = env.loop_key("model", name)
    rec = st.setdefault("model_loops", {}).setdefault(name, {})
    pending = rec.get("pending") or []
    if pending and isinstance(pending[0], list): pending = [i for ids in pending for i in ids]
    outcome, detail = env.loop_outcome(st, pending, now)
    due = env.loop_due(st, key, outcome, now, detail)
    if outcome is not None and outcome != "pending": rec["pending"] = []
    if due > now:
        lrec = st["loops"][key]
        env.log_line("model_loops", f"{name}: skip next {(due - now) / 3600:.1f}h (step {LOOP_STEPS_H[lrec['step']]:g}h, {lrec.get('outcome') or '-'}; last {rec.get('result') or '-'})")
        return None
    before = _stems(env.ROOT)
    env._queued.clear()
    try: result = body()
    finally: queued = list(env._queued); env._queued.clear()
    ids = list(dict.fromkeys([*queued, *sorted(_stems(env.ROOT) - before)]))
    rec["pending"] = ids
    rec["result"] = (result or "no model work").replace("\n", " ")[:300]
    # nothing queued (queue full, quota used) spent no tokens: "idle", the clock is left alone so the next tick tries again
    if ids: env.loop_due(st, key, "pending", now)
    else: st["loops"][key]["outcome"] = "idle"
    lrec = st["loops"][key]
    env.log_line("model_loops", f"{name}: run queued {len(ids)} (step {LOOP_STEPS_H[lrec['step']]:g}h, {lrec.get('outcome')}); {rec['result']}")
    return result


_SAID = {}


def said_done(base, *, env):
    """The row's brief ran and committed nothing: the worker says it is already done. Ask the coordinator, don't brief it again."""
    try: s = _history.status_file(env.ROOT).stat(); key = (str(env.ROOT), s.st_mtime_ns, s.st_size)
    except OSError: key = None
    if key is None or _SAID.get("at") != key:   # asked once per feedback row: 14 days of rows are read once per change
        _SAID.update(at=key, rows=[r for r in env.sw.status_rows(14 * 24) if len(r) > 4 and r[3] == "ok" and r[4] == "no-change"])
    return next((r for r in _SAID["rows"] if r[2].startswith(base + "-")), None)


def row_work_exists(repo, line, *, env):
    """False when the row names a runnable check (`pytest ...`) that already passes in repo: the work is gone."""
    m = RUNNERS.search(line or "")
    if not m or not repo or not pathlib.Path(repo).is_dir(): return True
    rc, _out = env.run("bash", "-c", m[1], cwd=repo, timeout=60)
    return rc != 0


# ---- 2 backfill
def queued_count(supply=True, *, env):
    """Queued briefs; supply=False leaves out supply- passes, so they never close another duty's queue gate."""
    return sum(supply or not f.name.startswith("supply-") for f in (env.ROOT / "queue").glob("*.md"))


def intake(*, env):
    """Drafts written by the drafting job: lint each, queue the good ones."""
    good, bad = [], 0
    for f in sorted(env.DRAFTS.glob("*.md")):
        if f.name.startswith("rows-") or time.time() - f.stat().st_mtime < 120: continue
        text = env.read(f).rstrip() + "\n" + env.QUALITY
        bid = f"bf-{re.sub(r'[^a-z0-9]', '', f.stem.lower())}-{time.strftime('%m%d%H%M')}"
        ok = env.swarm("lint-brief", str(f))[0] == 0 and not GATED.search(text.split("\n", 2)[-1].replace(env.QUALITY, "")) and env.add_brief(bid, text.encode()[:2000].decode("utf-8", "ignore"))
        if ok: good.append(bid)
        else: bad += 1
        if not env.DRY:
            to = env.DRAFTS / ("queued" if ok else "rejected"); to.mkdir(exist_ok=True); f.rename(to / f.name)
    return good, bad


def draft_slot(*, env):
    """Keep active drafts; retire a failed draft that has waited two ticks."""
    if any((env.ROOT / "taken").glob("draft-rows-*.md")):
        return "active draft"
    queued = sorted((env.ROOT / "queue").glob("draft-rows-*.md"))
    if not queued:
        return ""
    latest = {r[2]: r for r in env.sw.status_rows(12) if r[2].startswith("draft-rows-")
              and (r[3] in ("held", "ok", "dropped", "skipped", "outage", "quota", "stopped", "start")
                   or r[3].startswith("fail"))}
    # Do not retire young, merely held, or untraced briefs.
    now = time.time()
    for f in queued:
        rec = latest.get(f.stem)
        try:
            old = now - f.stat().st_mtime >= 3600
        except FileNotFoundError:
            return "active draft"  # a worker won the take
        if not old or not rec or not rec[3].startswith("fail"):
            return "active draft"
        age_h = env._row_age_h(rec, now)
        if age_h is None or not 1.0 <= age_h <= 12.0:
            return "active draft"
    for f in queued:
        if env.DRY:
            return "would retire failed draft " + f.stem
        rc, _ = env.swarm("drop", f.stem, "--why", "operator: failed draft waiting at least one hour")
        if rc:
            return "could not retire failed draft " + f.stem
    return ""


def draft(st, rows, gated=True, *, env):
    """One deepseek brief per 10 rows that code can't turn into a brief; each row is tried once a week."""
    return (env.model_loop(st, "draft", lambda: env._draft(st, rows)) or "") if gated else env._draft(st, rows)


def _draft(st, rows, *, env):
    done = st.setdefault("drafted", {})
    todo_rows = [r for r in rows if time.time() - done.get(r[0], 0) > 7 * 86400][:10]
    if not todo_rows: return ""
    if blocked := env.draft_slot():
        return ("" if blocked == "active draft" else "; " + blocked)
    name = "draft-rows-" + time.strftime("%m%d%H%M")
    listing = env.DRAFTS / f"rows-{name}.md"
    if not env.DRY:
        env.DRAFTS.mkdir(parents=True, exist_ok=True); listing.write_text("\n\n".join(f"{r[0]}: {r[1]}\ncheck: {r[2]}" for r in todo_rows))
    text = (f"cwd: {env.DRAFTS}\nlane: deepseek\nRead {listing}: open tasks. For each one that is bounded code work (under 20 min) in a repo you can "
            f"find under {env.WS} or {env.ROOT}, write {env.DRAFTS}/<row id>.md: line 1 'cwd: <absolute repo path>', line 2 'lane: any', then under 1200 bytes: "
            "the one change, the real end-to-end check command (run it once to see that it exists), and 'Last line: REPORT: sha, check, result'. "
            "Skip rows already fixed, needing a person, or only docs/review/cleanup.\nLast line: REPORT: ids written, ids skipped and why.\n")
    if not env.add_brief(name, text): return "; draft job refused"
    done.update({r[0]: time.time() for r in todo_rows})
    return f"; drafting {len(todo_rows)} rows ({name})"


def backfill(st, *, env):
    good, bad = env.intake()
    rec = st.get("model_loops", {}).get("draft", {})
    if good and rec:
        pending = rec.get("pending") or []
        rec["pending"] = list(dict.fromkeys([*(pending[-1] if pending and isinstance(pending[0], list) else pending), *good]))
    q = env.queued_count(supply=False)
    def body():
        if q >= 30: return f"queue {q} >= 30; drafts queued {len(good)}, rejected {bad}"
        landed, added, direct, vague = env.read(env.landed_file(env.ROOT)), good, [], []
        skipped = {"no runnable check": 0, "no repo": 0, "gated": 0, "already seen": 0, "already passing": 0}
        for rid, title, check, line in env.open_rows():
            repo, why = env.bounded(rid, title, check, line)
            base = "bf-" + re.sub(r"\W", "", rid).lower()
            if not repo:
                if why in ("no runnable check", "no repo"):
                    if env.seen(base, landed, env.ROOT): skipped["already seen"] += 1
                    else: skipped[why] += 1; vague.append((rid, title, check))
                elif why == "gated": skipped["gated"] += 1
                continue
            if len(added) < 8:
                if env.seen(base, landed, repo) or env.said_done(base): skipped["already seen"] += 1
                elif not env.row_work_exists(repo, line): skipped["already passing"] += 1
                else:
                    bid = base + time.strftime("-%m%d%H%M")
                    if env.add_brief(bid, env.brief_text(repo, rid, title, check)): added.append(bid); direct.append(bid)
        tail = (f"skipped {skipped['no runnable check']} no runnable check, {skipped['no repo']} no repo, "
                f"{skipped['gated']} gated, {skipped['already seen']} already seen"
                + (f", {skipped['already passing']} already passing" if skipped["already passing"] else "")) if not direct else f"{len(vague)} rows without repo/check"
        return f"queue {q}; added {', '.join(added) or 'none'}; drafts rejected {bad}; {tail}{env.draft(st, vague, gated=False)}"
    line = env.model_loop(st, "draft", body)
    return line if line is not None else f"queue {q}; drafts queued {len(good)}, rejected {bad}; draft loop not due"


def fillmod(*, env):
    """fill.py from the code dir, pointed at the (test-movable) ROOT."""
    m = env.module("fill_mod", env.CODE / "fill.py")
    m.ROOT = env.ROOT
    return m


def surge_used(R, now=None, *, env):
    vals = [v for l in QUOTA_LANES if l in R["lanes"] and (v := env.pool_used(R, l, now)) is not None]
    return max(vals) if vals else None


def _surge_pat(stem):
    return re.escape(stem) + r"(-[rt]\d+)?(-cont)*"


def surge_done(stem, *, env):
    pat = _surge_pat(stem)
    return [f for f in (env.ROOT / "done").glob(stem + "*.md") if re.fullmatch(pat, f.stem)]


def active_surge(cwd, *, env):
    files = ((env.ROOT / d).glob("surge-*.md") for d in ("queue", "taken"))
    return any(_hdr(env.read(f)).get("cwd") == cwd for fs in files for f in fs)


def next_surge_id(stem, *, env):
    pat = _surge_pat(stem)
    ids = [s for s in _stems(env.ROOT, ("queue", "taken", "done"), stem + "*.md") if re.fullmatch(pat, s)]
    if not ids: return stem
    nums = [int(m[1]) for x in ids if (m := re.fullmatch(re.escape(stem) + r"-r(\d+)(?:-cont)?", x))]
    return f"{stem}-r{max(nums, default=1) + 1}"


def sweep_key(kind, repo):
    return loop_key("sweep", kind, repo.lower())


def sweep_parts(tid, kinds):
    """(kind, repo) from a fill id like hunt-<repo>-20251222."""
    for kind in sorted(kinds, key=len, reverse=True):
        if tid.startswith(kind + "-"):
            m = re.match(r"(.+)-(?:\d{8}|t\d{6})$", tid[len(kind) + 1:])
            return kind, (m.group(1) if m else tid[len(kind) + 1:])
    return None, None


unowned = _config.unowned


def sweep_repos(R):
    repos = R.get("repos") or {}
    names = [*(repos.get("public") or []), *(repos.get("private") or []),
             *(os.path.basename(str(p).rstrip("/")) for p in (repos.get("extra_private") or []))]
    return [n for n in dict.fromkeys(names) if n not in unowned(R)]


def sweep_states(st, now=None, *, env):
    """Resolve the last run of every per-repo sweep loop; no model call, so it keeps running while loops back off."""
    now = time.time() if now is None else now
    out = []
    for key, rec in list(st.get("loops", {}).items()):
        if not key.startswith("sweep:") or not rec.get("pending"): continue
        outcome, detail = env.loop_outcome(st, rec["pending"], now)
        env.loop_due(st, key, outcome, now, detail)
        if outcome != "pending": rec["pending"] = []
        out.append(f"{key.split(':', 2)[-1]}={outcome}")
    return "; ".join(out)


def _sweep_pending(st, key, tid, now, *, env):
    rec = st.setdefault("loops", {}).setdefault(key, {"step": LOOP_START, "last": now, "outcome": ""})
    rec["pending"] = list(dict.fromkeys([*(rec.get("pending") or []), tid]))
    rec["result"] = f"queued {tid}"
    env.loop_due(st, key, "pending", now)


def standing_fill(st, *, env):   # no outer loop: it would back every sweep off together
    R = env.sw.load(); T = R.get("tick") or {}
    q = env.queued_count(supply=False)
    cheap = env.sw.offpeak_backlog(R, env.jload(env.ROOT / "pauses.json", {}).get("holds", {}), time.time())
    if not (q < T.get("refill_below", 120) or cheap): return f"queue {q} full"
    if env.DRY: return "dry: would fill"
    fm = env.fillmod(); now = time.time()
    kinds = [k for k in fm.KIND if k not in fm.skip_kinds(R)]
    due = [f"{k}:{r}" for k in kinds for r in env.sweep_repos(R) if env.loop_due(st, sweep_key(k, r), None, now) <= now]
    if not due: return f"queue {q}; sweeps not due"
    before = _stems(env.ROOT, ("queue",))
    rc, out = env.run(sys.executable, str(env.tool("fill.py", env.ROOT)), env.sw.fill_bucket(time.time()),
                      env=dict(os.environ, SWARM_SWEEP_DUE=",".join(due)))
    added = sorted(_stems(env.ROOT, ("queue",)) - before)
    if rc == 0:
        for tid in added:
            kind, repo = env.sweep_parts(tid, fm.KIND)
            if kind: env._sweep_pending(st, sweep_key(kind, repo), tid, now)
    env._queued.extend(added)
    if rc != 0: return f"fill failed rc={rc}: {(out or '')[:200]}"
    return f"queued {len(added)}: {', '.join(added)}" if added else (out or "nothing to fill")


_standing_fill = standing_fill

def surge(st, *, env):
    """Surge fill: quota lanes under 50% used, queue under 5, host load under 8 -> up to fill.surge_max briefs for public/safe repos."""
    return env.model_loop(st, "surge", lambda: env._surge(st)) or ""


def _surge(st, *, env):
    R = env.sw.load()
    limit = int((R.get("fill") or {}).get("surge_max", 6))
    if limit <= 0: return ""
    used = env.surge_used(R)
    if used is None or used >= 0.5: return ""
    if env.queued_count(supply=False) >= 5: return ""
    if os.getloadavg()[0] >= SURGE_LOAD: return ""
    fm = env.fillmod(); fm.CONF = R
    kinds = fm.surge_kinds(R)
    if not kinds: return ""
    repos = R.get("repos") or {}; W = repos.get("workspace", "")
    cand, seen = [], set()
    for name in list(repos.get("public") or []) + list(repos.get("safe") or []):
        p = os.path.normpath(name if os.path.isabs(name) else os.path.join(W, name))
        if p in seen or not os.path.isdir(p) or os.path.basename(p) in unowned(R): continue
        seen.add(p); cand.append((name, p))
    added = []; now = time.time()
    for name, cwd in cand:
        if len(added) >= limit: break
        if env.active_surge(cwd): continue
        kind = None
        for allow_done in (False, True):
            for k in (k for k in kinds if k in fm.KIND):
                stem = f"surge-{k}-{name.lower()}"
                if (allow_done or not env.surge_done(stem)) and fm.fresh(stem, cwd) \
                        and fm.work_exists(k, cwd) and env.loop_due(st, sweep_key(k, name), None, now) <= now:
                    kind = k; break
            if kind: break
        if not kind: continue
        stem = f"surge-{kind}-{name.lower()}"
        tid = env.next_surge_id(stem)
        text = fm.KIND.get(kind, "")
        if env.add_brief(tid, f"cwd: {cwd}\nlane: any\n{text}{fm.TAIL}"):
            added.append(tid); env._sweep_pending(st, sweep_key(kind, name), tid, now)
    return f"surged {len(added)}: {', '.join(added)}" if added else ""


def covered(jid, *, env):
    """Already answered elsewhere: Claude Duet wrote a verdict for it, or a later sandbox attempt (-sbxN) replaced it."""
    if any(re.search(rf"(?<![\w-]){re.escape(jid)}(?![\w-])", env.read(f)) for f in env.ROOT.glob("DUET*VERDICTS*.md")): return True
    if not (m := re.match(r"(.*)-sbx(\d+)", jid)): return False
    later = (re.match(rf"{re.escape(m[1])}-sbx(\d+)", f.stem) for d in ("queue", "taken", "done") for f in (env.ROOT / d).glob(m[1] + "-sbx*.md"))
    return any(n and int(n[1]) > int(m[2]) for n in later)


def _row_age_h(row, now, *, env):
    ep, md, _ = env.sr.row_stamp(row)
    if ep is not None: return max(0.0, (now - ep) / 3600.0)
    if md is None: return None
    t = time.gmtime(now); cur = t.tm_hour * 60 + t.tm_min
    return ((cur - md) % 1440) / 60.0


def _brief_path(jid, *, env, dirs=("done", "taken", "queue")):
    """The queued/running/finished brief file for an id, in evidence order."""
    return next((p for d in dirs if (p := env.ROOT / d / f"{jid}.md").exists()), None)


def _stale_brief(jid, *, env):
    p = _brief_path(jid, env=env)
    return env.read(p) if p else ""


def brief_work_exists(jid, text, *, env):
    """False when a retried brief's work has gone: cwd missing, base landed, or its sweep window empty."""
    cwd = _hdr(text).get("cwd", "")
    if cwd and not pathlib.Path(cwd).is_dir(): return False
    b = env.swarm_run.base(jid)
    if b in _landed_set(env, strip_swarm=True): return False
    return not cwd or env.fillmod().work_exists(b.split("-")[0], cwd)


def _has_successor(jid, *, env):
    """A later try of the same work: this id's own child anywhere, or a sibling of the chain that is queued, running or finished after it."""
    kids = ("cont", "retry", "rq")
    folded = (l.split("\t") for l in env.read(env.ROOT / "queue-merged" / "INDEX.tsv").splitlines())
    if any(len(c) > 1 and env.swarm_run.base(c[1]) == env.swarm_run.base(jid) for c in folded): return True   # a merged bundle carries this work
    if any((env.ROOT / d / f"{jid}-{s}.md").exists() for d in ("queue", "taken", "done") for s in kids): return True
    names = [n for s in kids if (n := f"{env.swarm_run.base(jid)}-{s}.md") != f"{jid}.md"]
    if any((env.ROOT / d / n).exists() for d in ("queue", "taken") for n in names): return True
    mt = lambda n: (env.ROOT / "done" / n).stat().st_mtime if (env.ROOT / "done" / n).exists() else 0
    own = mt(f"{jid}.md")
    return bool(own) and any(mt(n) > own for n in names)


def _stuck_line(jid, lane, why, *, env):
    if env.DRY: return
    with open(env.ROOT / "STUCK.md", "a") as fh:
        fh.write(f"- {time.strftime('%m-%d %H:%MZ', time.gmtime())} `{jid}` ({lane}) {why}\n")


def _notify_stuck(st, jid, lane, text, *, env):
    dp = env.done_push
    try: to = env.tele().submitter(jid, text)
    except Exception: to = ""
    if not to or to == "unknown": to = _config.site("launcher")
    b = base(jid)
    to = env.recipient.resolve(dp.recorded_of(jid, b), dp.brief_text_of(jid) or dp.brief_text_of(b) or text, to)
    env.post(st, to, f"swarm STUCK: {jid} stalled/no-op twice (last lane {lane}); see swarm/STUCK.md",
             key=f"noop-stuck-{b}")


def _mark_stuck(st, jid, lane, text, why, *, env):
    """Record and report one stalled brief through the two monkeypatchable owner hooks."""
    env._stuck_line(jid, lane, why)
    env._notify_stuck(st, jid, lane, text)


def requeue(st, *, env):
    """A brief that failed with no later ok runs once more on any lane; a queued brief pinned to a closed lane is re-pinned;
    a no-op/stalled (start/rate/stopped) job with no follow-up for over 2 h is requeued once as <id>-rq on another lane."""
    R, out = env.sw.load(), []
    last = {r[2]: r[3] for r in env.sw.status_rows(6) if len(r) > 3 and r[2] != "-" and (r[3] in ("ok", "dropped") or r[3].startswith("fail"))}
    for jid, status in last.items():
        f = env.ROOT / "done" / f"{jid}.md"
        if len(out) >= 3 or status in ("ok", "dropped") or re.search(r"rc=-(9|15)\b", status) or re.search(r"retry|^(rv|cover|docs2?|lint|gaps|slim|perf|edge|audit|bundle|draft)", jid) or not f.exists(): continue
        if env._has_successor(jid) or env.covered(jid): continue
        if env.DRY or env.swarm_run.requeue_once({"id": jid, "file": f}, f"Previous attempt ended {status}; satisfy it before ok.", "any", root=env.ROOT, on_stuck=lambda t, l, w: env._stuck_line(t["id"], l, w)):
            out.append(f"{jid}-retry")
    for f in (env.ROOT / "queue").glob("*.md"):
        text = env.read(f)
        lane = _hdr(text).get("lane", "any")
        if lane in R["lanes"] and not R["lanes"][lane]["cap"] and time.time() - f.stat().st_mtime > 7200:
            if not env.DRY: f.write_text(re.sub(r"(?m)^lane: .*$", "lane: any", text, count=1))
            out.append(f"{f.stem} {lane}->any")
    now = time.time()
    latest = {r[2]: r for r in env.sw.status_rows(48) if len(r) > 3 and r[2] != "-"}
    stuck_text, landed_ids, stale = env.read(env.ROOT / "STUCK.md"), None, 0
    for jid, r in latest.items():
        if stale >= 5: break
        state = r[3]
        noop_row = state in ("noop", "no_work", "no-change")
        if state == "stopped" and len(r) > 4 and r[4].startswith("cancelled:"): continue
        if not (noop_row or state in ("start", "stopped") or state.startswith("rate")): continue
        if jid.startswith("split-"): continue
        if noop_row and env.routing.noop_expected(jid): continue
        age = env._row_age_h(r, now)
        if age is None or age <= 2: continue
        if env._has_successor(jid) or re.search(rf"`{re.escape(jid)}`", stuck_text): continue
        text = env._stale_brief(jid)
        if not text or env.routing.report_only(jid, text): continue
        lane, reason = (r[1] if len(r) > 1 else ""), ""
        if not env.brief_work_exists(jid, text):
            cwd = _hdr(text).get("cwd", "")
            if landed_ids is None: landed_ids = _landed_set(env, strip_swarm=True)
            if not noop_row and env.swarm_run.base(jid) not in landed_ids and cwd and not pathlib.Path(cwd).is_dir():   # unfinished work is reported, never dropped in silence
                reason = "; its cwd is gone"
            else: continue
        elif jid.endswith("-rq"): reason = " on retry"
        elif not (nxt := env.routing.retry_lane(R, lane, ())): reason = "; no other build lane"
        if reason:
            _mark_stuck(st, jid, lane, text, f"last state {state} for over 2 h{reason}", env=env)
            stale += 1
            continue
        text = env.sr.with_by(text, f"ops_loop:{env.sr.brief_owner(jid, text)}")
        if env.add_brief(f"{jid}-rq", env.routing.retry_brief(text, nxt, lane)):
            out.append(f"{jid}-rq")
            stale += 1
    return ", ".join(out) or "nothing to requeue"


def pinned_watchdog(st, now=None, *, env):
    """A queued brief pinned to a lane with free cap that has not started in 10 min: one bus post to its submitter."""
    now = time.time() if now is None else now
    stalls = env.sw.pinned_stalls(conf=env.sw.load(), now=now, root=env.ROOT)
    if not stalls: return ""
    sent = []
    posted = st.get("posted", [])
    for tid, lane, age in stalls:
        key = f"stalled-pinned-{tid}"
        if key in posted: continue
        to = env.sw.submitter_for(tid, env._stale_brief(tid)) or _config.site("launcher")
        if to == "unknown": to = _config.site("launcher")
        msg = f"swarm stalled: {tid} queued for {age // 60} min pinned to {lane} with free cap, not started; see swarm status"
        if env.post(st, to, msg, key=key): sent.append(tid)
    return f"pinned stalls posted: {', '.join(sent)}" if sent else ""


# ---- supply: real module passes while a paid plan is under half its month
def supply_lanes(R, now, *, env):
    """Paid plan lanes under 50% of their month (no monthly window counts as under, a monthly window with no reading does not) with room now: not
    held, shorter windows under 90%."""
    rows, out = list(env.sw.status_rows(1)), []
    for lane, L in R["lanes"].items():
        if L.get("billing") != "plan" or L.get("cap", 0) <= 0 or env.pool_held(R, lane, rows, now): continue
        q = env.routing.lane_quota(R, lane, env.ROOT, now)
        month = next((w["used_pct"] for w in q["windows"] if w["kind"] == "monthly"), 0)
        if not q["held"] and month is not None and month < 50 and all((w["used_pct"] or 0) < 90 for w in q["windows"] if w["kind"] != "monthly"):
            out.append(lane)
    return out


def vendored(repo, base, paths, *, env):
    """Of paths (the tree of base): those a pass must not edit, being under a VENDORED.md directory (at the root: named in it)."""
    out = set()
    for v in (p for p in paths if os.path.basename(p) == "VENDORED.md"):
        d = os.path.dirname(v)
        text = "" if d else env.git(repo, "show", f"{base}:{v}")
        out |= {p for p in paths if (p.startswith(d + "/") if d else p in text)}
    return out


def marked(repo, base, path, *, env):
    """True when the file says in its first 5 lines that it is not ours to edit. Asked only of a path about to be taken: a git grep over whole trees cost 100 CPU-seconds a tick."""
    head = (env.gq(repo, "show", f"{base}:{path}") or "").split("\n", 5)[:5]
    return bool(re.search(SUPPLY_VENDOR_HEAD, "\n".join(head), re.I))


def supply_repo(repo, queued, passes, landed, now, *, env):
    """Module paths of one repo a pass may take now, largest first, and how many. queued: texts of this repo's queued and taken briefs;
    passes: {base id: (mtime, open, module)} of its supply passes in the last SUPPLY_DAYS."""
    # landed as the pass itself or through a resolver (rebase.py names): <id>-rs, res-<id>[-2], rb-[<repo>-]<id>
    hit = lambda b: any(re.fullmatch(r"(?:(?:rbb?|resb?)-(?:.*-)?)?" + re.escape(b) + r"(?:-cont|-retry|-rq|-\d+)*-(?:swarm|train|rs)", x) for x in landed)
    judged = sorted((t, b) for b, (t, open_, _) in passes.items() if not open_ and now - t >= SUPPLY_JUDGE_S)[-SUPPLY_DRY:]
    room = SUPPLY_OPEN - sum(open_ or (now - t < SUPPLY_JUDGE_S and not hit(b)) for b, (t, open_, _) in passes.items())
    base = env.tidy_base(repo)
    if not base or room <= 0 or (len(judged) == SUPPLY_DRY and not any(hit(b) for _, b in judged)): return [], 0
    taken = {m for _, _, m in passes.values()}
    taken |= set(env.git(repo, "log", f"--since={SUPPLY_DAYS}.days", "--no-merges", "--format=", "--name-only", "--branches=lane/*", "--not", base).splitlines())
    named = set().union(*(env.sw._files_named(t) for t in queued))
    mods = []
    tree = [line.split("\t", 1) for line in env.git(repo, "ls-tree", "-r", "-l", base).splitlines()]
    taken |= env.vendored(repo, base, [p for _, p in tree])
    only, ours = _config.site("supply_only").get(os.path.basename(repo), ""), "|".join(_config.site("supply_words")) or r"(?!)"
    for meta, path in tree:
        size = meta.split()[-1]
        if (size.isdigit() and 2000 <= int(size) <= 400_000 and SUPPLY_SRC.search(path) and re.search(only, path) and not SUPPLY_SKIP.search(path) and not re.search(ours, path, re.I) and path not in taken
                and not any(env.sw.covers(named, x) for x in (path, os.path.basename(path), f"{repo}/{path}"))):
            mods.append((int(size), path))
    return (p for _, p in sorted(mods, reverse=True) if not env.marked(repo, base, p)), room


def supply(st, now=None, *, env):
    """While a paid plan is under 50% and the queue holds under about two hours of work, queue module passes, one per repo in turn."""
    now = now or time.time()
    R = env.sw.load()
    most = int((R.get("fill") or {}).get("surge_max", 6))
    queued = env.queued_count()
    target = max(int((R.get("schedule") or {}).get("total", 20)), int(2 * (env.sw.drain_rate(2, env.ROOT) or 0)))
    want = min(most, target - queued)
    if want <= 0 or not (lanes := env.supply_lanes(R, now)): return ""
    cache = {}
    def key(cwd):
        if cwd not in cache:   # a worktree counts as its repo
            common = env.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir").strip() if cwd else ""
            cache[cwd] = os.path.realpath(os.path.dirname(common)) if common.endswith("/.git") else env.sw._repo_key(cwd)
        return cache[cwd]
    briefs, passes = {}, {}
    for d in ("queue", "taken", "done", "queue-parked", "queue-merged"):
        live = d in ("queue", "taken")
        for f in (env.ROOT / d).glob("*.md" if live else "supply-*.md"):
            try: t, text = f.stat().st_mtime, f.read_text(errors="replace")
            except OSError: continue
            h = _hdr(text)
            repo = key(h.get("cwd", ""))
            if live: briefs.setdefault(repo, []).append(text)
            if f.stem.startswith("supply-") and (live or now - t < SUPPLY_DAYS * 86400):
                mine, bid = passes.setdefault(repo, {}), base(f.stem)
                was_t, was_live, was_mod = mine.get(bid, (0, False, ""))   # one pass: the original and its -cont/-retry
                mine[bid] = (max(t, was_t), live or was_live, h.get("paths") or was_mod)
    landed = _landed_set(env)
    L = R.get("landing") or {}
    repos = {key(p) for p in [*(L.get("auto") or []), *(L.get("pr_only") or [])] if os.path.isdir(p) and os.path.basename(p) not in unowned(R) and not re.search("|".join(["execution", *_config.site("supply_words")]), os.path.basename(p))}   # these repos are order and trading code
    turn = []
    for repo in sorted(repos, key=lambda r: (max((t for t, _, _ in passes.get(r, {}).values()), default=0), r)):
        mods, room = env.supply_repo(repo, briefs.get(repo, []), passes.get(repo, {}), landed, now)
        if mods: turn.append([repo, iter(mods), room])
    fm, added = env.fillmod(), []
    slug = lambda s: re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    while turn and len(added) < want:
        for item in list(turn):
            repo, mods, room = item
            path = next(mods, None) if room > 0 and len(added) < want else None
            if path is None:
                turn.remove(item); continue
            name = f"{slug(os.path.basename(repo))}-{slug(path)}"
            if len(name) > 48: name = f"{name[:41].rstrip('-')}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"
            tid = f"supply-{name}-{time.strftime('%Y%m%d', time.gmtime(now))}"
            if env.add_brief(tid, f"cwd: {repo}\nlane: any\ntier: 2\npri: 4\npaths: {path}\n{fm.SUPPLY.format(path=path)}{fm.TAIL}"):
                added.append(tid); item[2] -= 1
    return f"queue {queued}/{target}, under 50%: {', '.join(lanes)}; queued {len(added)}: {', '.join(added)}" if added else ""


# ---- 3 ask reconciliation
def mentions(rid, branch):
    """Branch name carries the row id: 583 in x-583-1218b or gap583-1218, never inside a longer number; TU35 as tu35."""
    if re.fullmatch(r"\d{3,4}[a-z]?", rid): return bool(re.search(rf"(?<!\d){rid}(?![\da-z])", branch))
    if re.fullmatch(r"[A-Za-z]+-?\d+[a-z]?", rid): return bool(re.search(rf"(?<![a-z0-9]){rid.lower().replace('-', '-?')}(?![0-9a-z])", branch.lower()))
    return False


def _brief_cwds(branch, env):
    """Yield (jid, cwd) for a landed branch's brief across done/ then taken/."""
    jid = branch.removeprefix("lane/").removesuffix("-swarm")
    for d in ("done", "taken"):
        if cwd := _hdr(env.read(env.ROOT / d / f"{jid}.md")).get("cwd"):
            yield jid, cwd


def proof(branch, *, env):
    """(sha, file) for a landed swarm branch, found in the repo its brief named."""
    for jid, cwd in _brief_cwds(branch, env):
        sha = env.git(cwd, "log", "--all", "--merges", "-1", "--format=%h", "--fixed-strings", f"--grep={jid}") or env.git(cwd, "rev-parse", "--short", "--verify", "-q", branch)
        if sha:
            files = env.git(cwd, "show", "--first-parent", "--name-only", "--format=", sha).split()
            return sha, f"{cwd}/{files[0]}" if files else cwd
    return None


def checked(rid, branch, sha, line, *, env):
    """The row's own check, re-run on the merged default branch. Only this loop's briefs (bf-<id>-) cover a whole row:
    any other branch naming a row usually landed one part of it."""
    if not branch.startswith(f"lane/bf-{re.sub(r'[^a-z0-9]', '', rid.lower())}-"): return None
    _, cwd = next(_brief_cwds(branch, env), (None, None))
    m = RUNNERS.search(line)
    if not cwd or not m or env.run("git", "-C", cwd, "merge-base", "--is-ancestor", sha, "HEAD")[0]: return None
    return m[1] if env.run("bash", "-c", m[1], cwd=cwd, timeout=600)[0] == 0 else None


def edit_ledger(name, rid, change, *, env):
    """Rewrite the one open row with this id."""
    f = env.LEDGER / name
    lines = env.read(f).splitlines(keepends=True)
    for i, l in enumerate(lines):
        if re.match(rf"(\| *{re.escape(rid)} *\||- \[ \] {re.escape(rid)} \|)", l):
            new = change(l.rstrip("\n"))
            if new and not env.DRY: lines[i] = new + "\n"; f.write_text("".join(lines))
            return bool(new)
    return False


def close_row(rid, receipt, *, env):
    def asks(l):
        c = l.split("|")
        if len(c) < 9: return None
        c[6] = f" CLOSED {receipt}; was: {c[6].strip()} "
        return "|".join(c)
    return env.edit_ledger("ASKS.md", rid, asks) or env.edit_ledger("FLEET_TASKS.md", rid, lambda l: l.replace("- [ ]", "- [x]", 1) + f" | {receipt}")


def fold_duplicates(*, env):
    """Open ASKS rows with word-for-word the same ask: later ones are folded into the first."""
    first, out = {}, []
    for c in _asks_cells(env.read(env.LEDGER / "ASKS.md")):
        if len(c) < 7 or not c[5].startswith("OPEN"): continue
        rid, words = c[0], " ".join(c[2].lower().split())
        if len(words) < 40 or words.startswith("ops_loop"): continue
        if words not in first: first[words] = rid
        elif env.close_row(rid, f"FOLDED into {first[words]} (same words)"): out.append(f"{rid}->{first[words]}")
    return out


def reconcile(st, *, env):
    landed = [b for b in env.read(env.landed_file(env.ROOT)).split() if b.startswith("lane/") and not b.startswith(("lane/rv-", "lane/rv2-", "lane/split-"))]
    found, closed, still_open = {}, [], set()
    for rid, _, _, line in env.open_rows():
        still_open.add(rid)
        if re.search(r"RECEIPT:\s*(sha|bus|hash|keys|swarm)", line): continue
        if r := env.said_done("bf-" + re.sub(r"\W", "", rid).lower()):
            found[rid] = f"| {rid} | {r[2]} (no commit: already done?) | - | out/{r[2]}.{r[1]}.log |"
            continue
        for b in reversed(landed):
            if env.mentions(rid.lower().replace("-", ""), b) or env.mentions(rid, b):
                if p := env.proof(b):
                    if (cmd := env.checked(rid, b, p[0], line)) and env.close_row(rid, f"RECEIPT: sha:{p[0]} (ops_loop: `{cmd}` rc 0)"):
                        closed.append(f"{rid} sha:{p[0]}")
                    else: found[rid] = f"| {rid} | {b} | sha:{p[0]} | {p[1]} |"
                    break
    folded = env.fold_duplicates()
    lint = (path := _config.site_path("dup_lint")) and env.module("dup_lint", path)
    dups = list(lint.issues(lint.parse(env.LEDGER / "ASKS.md"))) if lint else []
    env.put("ASKS_PROPOSALS.md", "# Landed work naming an open row (coordinator: does the diff cover the whole ask?)\n| row | branch | sha | file |\n|---|---|---|---|\n"
        + "\n".join(found.values()) + "\n\n## Likely duplicates\n" + "\n".join(dups) + "\n")
    if set(found) - set(st.get("proposed", [])):
        env.post(st, _config.site("coordinator"), f"ops-loop: landed work to confirm for rows {', '.join(found)}: swarm/ASKS_PROPOSALS.md")
    gone = [r for r in st.get("proposed", []) if r not in still_open]
    if closed or gone: env.post(st, _config.site("launcher"), f"ops-loop: asks closed on a checked receipt: {', '.join(closed + gone)}")
    st["proposed"] = list(found)
    return f"closed {', '.join(closed) or 'none'}; folded {', '.join(folded) or 'none'}; {len(found)} to confirm; {len(dups)} likely duplicates"


def drop(root, tid, why, *, header, place_of, db_path, tidy_reap):
    """Move queued brief `tid` to done/ and write its dropped STATUS row; a job that already ended is just closed.
    `header` is the brief's parsed header, `place_of` says where an id's brief is now."""
    who = _history.current_session()
    def record():   # the status line, the branch trace and the task row; dropping one round (-r2, -cont) leaves its task open
        with open(_history.status_file(root), "a") as fh: fh.write("\t".join([_history.ts_stamp(), "-", tid, "dropped", why] + ([f"by={who}"] if who else [])) + "\n")
        _history.append_dropped(root, branches, why)
        heir = _history.successor_id(why)
        going = any(_task.canonical(p.stem) == tid for p in (root / "taken").glob(f"{tid}-*.md"))
        if tid == _task.canonical(tid) != _task.canonical(heir) and not going:
            try: _task.archive_task(db_path(), tid, why=why, replaced_by=heir or None)
            except sqlite3.Error as e: print(f"warning: task row of {tid} not closed ({e})")
    src, dst = root / "queue" / f"{tid}.md", root / "done" / f"{tid}.md"
    cwd = header.get("cwd", "")
    ok, err, kind, target = _history.validate_why(why, cwd or ".", [f"lane/{tid}-swarm", header.get("branch", ""), header.get("commit", "")])
    if not ok: sys.exit("drop: " + err)
    if kind in ("dup-of", "superseded-by"):
        rec = _history.latest_rows_all(root, 0).get(target)
        done = (root / "done" / f"{target}.md").exists() or (root / "queue-merged" / f"{target}.md").exists()
        known = target != tid and not (rec and _history.report_outcome(rec) == "fail") and (place_of(target) or done or rec or (cwd and (_proof.lane_ref(cwd, target) or _proof.lane_ref(cwd, f"lane/{target}-swarm"))))
        if not known: sys.exit(f"drop: {kind}:{target} names no live or finished brief, job or branch (accepted: a job id, an existing branch, or an id with a done/<id>.md or dropped row)")
    stem = re.sub(r"-(train|rs|fix|land)$", "", tid)
    branches = sorted({f"lane/{tid}-swarm", *(f"lane/{stem}-{s}" for s in ("train", "rs", "fix", "land")), *([header["branch"]] if header.get("branch") else [])})
    if not src.exists():
        place = place_of(tid)
        if place: sys.exit(f"drop: {tid} is {'running' if place == 'taken' else 'parked'} ({place}/), not queued")
        c = _history.latest_rows_all(root, 0).get(tid)
        if not c: sys.exit(f"drop: no brief {tid} in the queue")
        if c[3] == "dropped": sys.exit(f"drop: {tid} already closed")
        record(); print(f"closed {tid} (already ended {c[3]})" + _history.ahead_note(_history.ahead_counts(cwd, branches)))
        if kind in ("void", "rejected", "operator"):   # the job is not wanted: neither is the brief that continues it
            for p in sorted(p for d in ("queue", "taken") for p in (root / d).glob(f"{tid}-*.md") if _history.CHAIN_RE.fullmatch(p.stem[len(tid):])):
                if p.parent.name == "taken": print(f"{p.stem} continues it and is running: swarm cancel {p.stem}")
                else: drop(root, p.stem, why, header={"cwd": cwd, **_brief.parse_headers(p.read_text(errors="replace"))[0]}, place_of=place_of, db_path=db_path, tidy_reap=tidy_reap)
        return
    if dst.exists():
        n = int(time.time())
        while (root / "done" / f"{tid}.dropped-{n}.md").exists(): n += 1
        dst = root / "done" / f"{tid}.dropped-{n}.md"
    dst.parent.mkdir(parents=True, exist_ok=True); src.rename(dst); record()
    if (root / "work").is_dir():
        try:
            text = dst.read_text(errors="replace")
            cwd = next((l.split(":", 1)[1].strip() for l in text.splitlines()[:1] if l.startswith("cwd:")), "")
            if cwd: tidy_reap(cwd, branches, root=root)
        except Exception: pass
    if (chain := _history.CHAIN_RE.sub("", tid)) != tid:
        f = root / "pushed.json"
        if f.exists():
            seen = _landing_state.json_read(f, {})
            if isinstance(seen, dict) and seen.get(chain, {}).get("skipped") == "retry-pending":
                seen.pop(chain, None); tmp = f.with_name(f.name + ".tmp"); tmp.write_text(json.dumps(seen, indent=1) + "\n"); tmp.replace(f)
    print(f"dropped {tid} (done/{dst.name})" + _history.ahead_note(_history.ahead_counts(cwd, branches)))


def cancel(root, tid, why, *, drop_queued, scope_name):
    """Stop a job in any state: a queued brief drops (`drop_queued(tid, why)`), a running one gets a live/ID.cancel
    marker the runner honours. The scope is stopped when this host has one; with none (a box, an API tool, the first
    seconds) the marker alone tells the runner."""
    if (root / "queue" / f"{tid}.md").exists():
        try: return drop_queued(tid, why if _history.parse_why(why)[0] else "operator: " + why)
        except SystemExit:
            if not (root / "taken" / f"{tid}.md").exists(): raise
    src, dst = root / "taken" / f"{tid}.md", root / "done" / f"{tid}.md"
    if not src.exists():
        if dst.exists(): print(f"cancel: {tid} already finished (done/{tid}.md)"); return
        sys.exit(f"cancel: {tid} is not queued or running")
    live = root / "live"; live.mkdir(exist_ok=True)
    tmp = live / f".{tid}.cancel.tmp"; tmp.write_text(why + "\n"); tmp.replace(live / f"{tid}.cancel")
    try: r = subprocess.run(["systemctl", "--user", "kill", "--signal=SIGTERM", scope_name(tid) + ".scope"], capture_output=True, text=True)
    except OSError: r = None
    print(f"cancelled {tid}" if r is not None and not r.returncode else f"stopping {tid}")
