"""Intake, backfill, surge, requeue and ask reconciliation duties for the ops loop. Every runtime hook arrives in `env`; duties tests monkeypatch (add_brief, backfill, standing_fill, surge, requeue, reconcile, edit_ledger, close_row) run as `env.<name>(...)`."""
import logging
import inspect, json, os, pathlib, re, sqlite3, subprocess, sys, tempfile, time, types

from swarm.core import config as _config, settings, brief as _brief, history as _history, task as _task
from swarm.core.paths import CHAIN, fit_id, git_repo, id_name  # noqa: F401 (worker/tests import the helper through either module)
from swarm.core.landing import proof as _proof, state as _landing_state

_GATED = r"\b(credentials?|api keys?|sign[- ]?in|log ?in)\b"
RECEIPT = re.compile(r"RECEIPT:\s*(sha|bus|hash|keys|swarm)|\bmerged [0-9a-f]{7}|\bPR ?\d+ merged|\bCLOSED\b|\bDROPPED\b")
CHECKABLE = re.compile(r"test|check|fixture|pytest|assert", re.I)
LOOP_STEPS_H = (3, 6, 12, 24, 48, 96, 168, 720)   # frequent to monthly: each empty round doubles the gap
LOOP_START = 0
RUNNERS = re.compile(r"`((?:uv run|pytest|python3 -m pytest|sh test|bash test|npm test|npm run test|cargo test|go test)[^`;&|<>$()]*)`")

def gated(text):
    """True for work no job may do alone: signing in, handling keys, and the installation's site.gated_words."""
    return bool(re.search("|".join([_GATED, *settings.get("site.gated_words")]), text, re.I))


GATED = types.SimpleNamespace(search=gated)   # what the feedback add-on asks


def asks_file():
    """Path of the table of open requests (a bare name is in the ledger folder); "" when the installation keeps none."""
    return str(settings.path("site.asks_file") or "")


def asks_open_file():
    """File name of the open-asks cache in the ledger folder; "" when not read."""
    return settings.get("site.asks_open_file")


def fleet_tasks_file():
    """File name of the fleet task rows in the ledger folder; "" when not read."""
    return settings.get("site.fleet_tasks_file")


def asks_table_file(root):
    """The asks table for a checkout root: site.asks_file, else site.asks_file_name beside the root."""
    return settings.path("site.asks_file") or pathlib.Path(root).parent / settings.get("site.asks_file_name")


def ledger_file_names():
    """The ledger files an ask row lives in, skipping any that are unset."""
    return [name for name in (asks_file(), asks_open_file(), fleet_tasks_file()) if name]


def base(tid):
    """The job id without its -cont, -retry and -rq suffixes."""
    return CHAIN.sub("", tid or "")


BOX_GROUP_BLOCK = ("session", "media", "after", "where", "run", "env", "worktree", "branch",
                   "model", "variant", "speed", "consumes", "scratch", "keep")


def box_project_key(cwd, private=False, git=None):
    """Grouping key for box work: the repo top-level (or cwd outside git) plus its privacy class."""
    top = git(cwd, "rev-parse", "--show-toplevel") if git else ""
    return os.path.realpath(top or cwd), bool(private)


def box_groupable_options(opts):
    """Plain model briefs can share a sequenced box; custom sandboxes, sessions, media, dependencies and per-job model contracts cannot."""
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
    """Stripped pipe-table cell lists from the rows of the asks file."""
    for line in text.splitlines():
        if line.startswith("|"):
            yield [x.strip() for x in line.strip().strip("|").split("|")]


# ---- shared: open rows of the asks file and FLEET_TASKS.md
def asks_closed(*, env):
    """Ids the asks file already shows CLOSED: a stale ASKS_OPEN.json row must not queue work."""
    return {c[0] for c in _asks_cells(env.read(env.LEDGER / asks_file())) if len(c) >= 6 and c[5].startswith("CLOSED")}


def open_rows(*, env):
    """(id, title, check, whole line) for every open row in both ledgers; none without site.asks_file."""
    if not asks_file(): return
    closed = env.asks_closed()
    for r in (env.jload(env.LEDGER / asks_open_file(), []) if asks_open_file() else []):
        c = r["cells"]
        if r.get("open_status") and len(c) >= 6 and str(c[0]) not in closed:
            m = re.search(r"(?:RECEIPT owed|RECEIPT:|receipt =|closes (?:on|when))\s*(.+)", " ".join(c[5:]), re.I)
            yield c[0], c[2], m[1] if m else "", " | ".join(c)
    for line in (env.read(env.LEDGER / fleet_tasks_file()).splitlines() if fleet_tasks_file() else []):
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


def repo_name(cwd, *, env=None):
    """Repository name a brief cwd belongs to: its origin remote, else its common git dir, else the folder name."""
    c = os.path.expanduser(str(cwd or "").strip())
    if not c: return ""
    git = getattr(env, "git", None) if env is not None else None
    key = _proof.repo_key(c) if os.path.isdir(c) else ""
    if key and (os.path.basename(key) == ".git" or os.path.isdir(os.path.join(key, "objects"))):
        url = ((git(c, "remote", "get-url", "origin") if git else _proof._run(c, "remote", "get-url", "origin")[1]) or "").strip()
        if url and (name := re.split(r"[/:]", url.rstrip("/"))[-1].removesuffix(".git")) and name: return name
        if os.path.basename(key) == ".git": return os.path.basename(os.path.dirname(key))
        top = ((git(c, "rev-parse", "--show-toplevel") if git else _proof._run(c, "rev-parse", "--show-toplevel")[1]) or "").strip()
        if top: return os.path.basename(top.rstrip("/")).removesuffix(".git")
    return os.path.basename(key or os.path.realpath(c.rstrip("/") or c)).removesuffix(".git")


def runnable_check(repo, title, check, line=""):
    """A runnable check for a row: its own check when it names one, a backticked runner in the row, or the repo's test suite."""
    if CHECKABLE.search(check or ""): return check
    m = RUNNERS.search(line or "") or RUNNERS.search(title or "")
    if m: return m[1]
    root = pathlib.Path(repo) if repo else None
    if not root or not root.is_dir(): return ""
    if any((root / f).exists() for f in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")) or (root / "tests").is_dir() or any(root.glob("test_*.py")):
        if (root / "uv.lock").exists() and (root / "pyproject.toml").exists(): return "uv run --frozen python -m pytest -q"
        return "python3 -m pytest -q"
    if (root / "package.json").exists(): return "npm test"
    if (root / "Cargo.toml").exists(): return "cargo test"
    if (root / "go.mod").exists(): return "go test ./..."
    if (root / "Makefile").exists(): return "make test"
    return ""


def bounded(rid, title, check, line, *, env):
    """(repo, None) when the row can be a brief, else (None, why)."""
    if RECEIPT.search(line): return None, "has receipt"
    if gated(title + " " + check): return None, "gated"
    repo = env.repo_of(check + " " + title)
    if not runnable_check(repo, title, check, line): return None, "no runnable check"
    if repo and repo_name(repo, env=env) in unowned(env.sw.load()): return None, "unowned repo"
    return (repo, None) if repo else (None, "no repo")


def brief_text(repo, rid, title, check, *, env):
    text = (f"cwd: {repo}\nlane: any\nOpen task {rid}: {title[:600]}\nDone when this check passes, run end to end inside your worktree "
            f"(replace any cd to the main checkout with the worktree): {check[:400]}\nRead AGENTS.md and CLAUDE.md first. Commit on the branch; keep it local."
            "\nIf it is already done or cannot be reproduced, say so and commit nothing.\n" + env.QUALITY + "Last line: REPORT: sha, the check command and its result.\n")
    return text.encode()[:1500].decode(errors="ignore")


def row_busy(base, *, env):
    """True when a live or held job already works this row, whatever its id prefix (bf-, fx-, asks...)."""
    rid = base.removeprefix("bf-") if base.startswith("bf-") else ""
    if not rid or rid == base: return False
    rx = re.compile(r"(?<![0-9A-Za-z])(?:asks?)?" + re.escape(rid) + r"(?![0-9A-Za-z])", re.I)
    ids = _stems(env.ROOT, ("queue", "taken"))
    try:
        ids.update(_row_status(env)["busy"])
    except Exception as exc: logging.getLogger(__name__).debug("busy row status failed: %s", type(exc).__name__)
    return any(rx.search(j) for j in ids)


def seen(bid, landed, repo, *, env):
    """A brief for this row is queued, running, landed, waiting on its branch, or ran in the last 6 h."""
    if _stems(env.ROOT, ("queue", "taken"), bid + "-*.md") or bid + "-" in landed or row_busy(bid, env=env): return True
    if any(time.time() - f.stat().st_mtime < 6 * 3600 for f in (env.ROOT / "done").glob(bid + "-*.md")): return True
    return bool(env.git(repo, "branch", "--list", f"lane/{bid}*", "--no-merged", "HEAD"))


def loop_key(*parts):
    return ":".join(str(p) for p in parts)


def loop_due(st, key, outcome=None, now=None, detail=None, start_step=LOOP_START):
    """Next due time for one loop (epoch): find -> its first step, empty -> one step out, pending/error keep the step; the step, outcome and find live in ops_state.json['loops'][key], pending never due again. start_step raises the loop's floor (3 h unless named)."""
    now = time.time() if now is None else now
    start = max(0, min(int(start_step), len(LOOP_STEPS_H) - 1))
    rec = st.setdefault("loops", {}).setdefault(key, {"step": start, "last": 0, "outcome": ""})
    rec.setdefault("step", start); rec.setdefault("last", 0)
    step = max(start, min(int(rec["step"]), len(LOOP_STEPS_H) - 1))
    rec["step"] = step
    if outcome is not None:
        if outcome == "find":
            step = rec["step"] = start
            rec["reset_by"] = detail or rec.get("reset_by") or ""
        elif outcome == "empty":
            step = rec["step"] = min(len(LOOP_STEPS_H) - 1, step + 1)
        rec["outcome"] = outcome
        rec["interval_h"] = LOOP_STEPS_H[step]
        if outcome != "pending": rec["last"] = now
    else:
        rec["interval_h"] = LOOP_STEPS_H[step]
    return float("inf") if rec.get("outcome") == "pending" else rec["last"] + LOOP_STEPS_H[step] * 3600


def loop_scan(env):
    """The landed ids and latest STATUS rows one batch of loop-outcome checks shares."""
    try: rows = {r[2]: r for r in env.sw.status_rows(7 * 24) if len(r) > 3 and r[2]}
    except Exception: rows = {}
    return {"landed": _landed_set(env), "rows": rows}


def _non_report_files(files):
    """True when any path is beyond the report/notes files a report-only branch leaves behind."""
    return any(f and not _landing_state.REPORT_FILE.search(f) and not _landing_state.REPORT_DIFF.search(f) for f in files)


def _commit_touches_fix(repo, sha, main_sha):
    """True when the landing commit on main changes a file other than report/notes files."""
    rc, parents = _landing_state.git_output(repo, "rev-list", "--parents", "-n", "1", sha)
    if rc: return False
    ps = parents.split()
    if len(ps) > 1:
        rc, files = _landing_state.git_output(repo, "diff", "--no-renames", "--name-only", ps[1], sha)
    else:
        rc, files = _landing_state.git_output(repo, "diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", sha)
    return rc == 0 and _non_report_files(files.splitlines())


def _held_on_main(repo, sha, main_sha):
    """True when commit sha is on main, or its patch is already there under another sha."""
    rc, _ = _landing_state.git_output(repo, "merge-base", "--is-ancestor", sha, main_sha)
    if rc == 0: return True
    rc, out = _landing_state.git_output(repo, "cherry", main_sha, sha)
    lines = [l for l in out.splitlines() if l] if rc == 0 else []
    return bool(lines) and all(l.startswith("-") for l in lines)


def _fix_sha_on_main(repo, sha, main_sha):
    full = _proof._rev(repo, sha)
    return bool(full) and _proof._on(repo, full, main_sha) and _commit_touches_fix(repo, full, main_sha)


def landed_fix_on_main(root, bid):
    """True when brief bid's own repo main already holds a non-report fix its dropped/report-only branch made."""
    root = pathlib.Path(root)
    try: brief = _landing_state.brief_text(root, bid)
    except Exception: brief = ""
    m = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t\r]*$", brief)
    if not m: return False
    cwd = os.path.expanduser(m.group(1).strip())
    repo = _landing_state.repo_of(cwd) if os.path.isdir(cwd) else ""
    if not repo: return False
    main = _landing_state.default_branch(repo)
    main_sha = _proof._rev(repo, main)
    if not main_sha: return False
    branches = [f"lane/{bid}-swarm", f"lane/{bid}"]
    try:
        for cells in _landing_state.tsv_rows(root / "dropped.tsv"):
            if cells and cells[0].startswith("lane/") and (bid in cells[0] or any(bid in c for c in cells[1:3])):
                branches.append(cells[0])
    except Exception: pass
    for br in dict.fromkeys(branches):
        br = br.removeprefix("refs/heads/")
        ref = _proof.lane_ref(repo, br)
        if not ref: continue
        if _proof.landed_proof(repo, br, main_sha)[0]: return True
        tip = _proof._rev(repo, ref)
        if not tip: continue
        try: base = _proof._creation_base(repo, ref)
        except Exception: base = ""
        if base and base != tip:
            rc, out = _landing_state.git_output(repo, "rev-list", "--no-merges", f"{base}..{tip}")
            for sha in (out.splitlines() if rc == 0 else []):
                rc2, files = _landing_state.git_output(repo, "diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", sha)
                if rc2 == 0 and _non_report_files(files.splitlines()) and _held_on_main(repo, sha, main_sha): return True
    texts = [brief]
    for p in (root / "out" / f"{bid}.patch", root / "done" / f"{bid}.md", root / "done" / f"REPORT-{bid}.md"):
        try: texts.append(p.read_text(errors="replace"))
        except OSError: pass
    try:
        rows = {r[2]: " ".join(r[3:]) for r in env_status_rows(root) if len(r) > 3 and r[2] == bid}
    except Exception: rows = {}
    texts += list(rows.values())
    for text in texts:
        if not text: continue
        kind, sha = _proof.claim_landed(repo, main_sha, text)
        if kind == "landed" and _commit_touches_fix(repo, sha, main_sha): return True
        for mm in re.finditer(r"(?i)\b(?:landed|merged|pr)\b[^\n]{0,160}?\b([0-9a-f]{7,40})\b", text):
            if _fix_sha_on_main(repo, mm.group(1), main_sha): return True
        for sha in re.findall(r"\bsha=([0-9a-f]{7,40})\b", text):
            if _fix_sha_on_main(repo, sha, main_sha): return True
    rc, log = _landing_state.git_output(repo, "log", "--format=%H%x00%B%x00", main_sha)
    if rc == 0:
        parts = log.split("\0")
        for sha, msg in zip(parts[::2], parts[1::2]):
            if bid in msg and _commit_touches_fix(repo, sha.strip(), main_sha): return True
    return False


def env_status_rows(root):
    """Every status row for a root, parsed on demand."""
    return _history.raw_cells(_history.status_file(root))


def loop_outcome(st, ids, now=None, *, env, scan=None):
    """(find|empty|pending|error, landed id) for one run's brief ids: landed proof is a find, a live or written-unmerged branch is pending, a no-change/dropped/brief failure empty, provider/requeue failure keeps the step."""
    ids = [i for i in dict.fromkeys(ids or []) if i]
    if not ids: return None, None
    scan = loop_scan(env) if scan is None else scan
    landed = scan["landed"]
    tried = st.get("tried") or {}
    def hit(i): return tried.get(i) == "landed" or any(x == i or x.startswith(i + "-") for x in landed)
    won = next((i for i in ids if hit(i)), None)
    if won: return "find", won
    rows = scan["rows"]
    live = _stems(env.ROOT)
    err = False
    for i in ids:
        if i in live: return "pending", None
        r = rows.get(i)
        if not r: continue   # gone from queue/taken with no STATUS: a stale id, not evidence
        state, detail = r[3], " ".join(r[4:])
        if state in ("ok", "noop", "no_work"):
            if "no-change" in detail or "commits=0" in detail: continue
            ep = _history.row_stamp(r)[0]   # written but unmerged holds the loop for a day, not for ever
            if ep is None or (now or time.time()) - ep < 86400: return "pending", None
        elif state in ("dropped", "skipped"):
            if landed_fix_on_main(env.ROOT, i): return "find", i
            continue
        elif state.startswith("fail") or state in ("outage", "quota", "stop", "stopped", "requeue"):
            if re.search(r"provider|rate.?limit|quota|outage|requeue|rc=-(9|15)|stream|timeout", f"{state} {detail}", re.I): err = True
        else: return "pending", None
    return ("error" if err else "empty"), None


ID_PLACES = ("queue", "taken", "done", "queue-merged")   # a parked or rejected brief is sent again, corrected, under its own id


def id_holder(root, tid):
    """(place, headers, text) of the brief already holding an id."""
    for d in ID_PLACES:
        p = pathlib.Path(root) / d / f"{tid}.md"
        if p.exists():
            try: text = p.read_text(errors="replace")
            except OSError: text = ""
            return d, _hdr(text), text
    return "", {}, ""


def _explicit_repo(path, tid="", text="", declared=""):
    """A usable repo path for an id whose brief cwd is gone: the repo: header or the removed worktree's owning repo."""
    p = os.path.expanduser(str(path or "").strip())
    if p and os.path.isdir(p): return p
    d = os.path.expanduser(str(declared or "").strip())
    if d and os.path.isdir(d): return d
    return (_brief.worktree_repo(p, tid, text) if p else "") or p


def review_id_collision(root, tid, cwd, repo=""):
    """Why rv-<id> in cwd collides with the automatic review namespace of <id> held in another repo, else ''."""
    m = re.match(r"rv\d*-(.+)$", tid or "")
    if not m: return ""
    m1 = m[1].removesuffix("-nodiff")
    # A job id may itself end in -rq; prefer the held target that preserves it.
    no_cont = re.sub(r"(-cont|-retry)+$", "", m1)
    one_rq = re.sub(r"-rq\d*$", "", no_cont)
    no_rq = re.sub(r"(-cont|-retry|-rq\d*)+$", "", m1)
    candidates = []
    for c in (no_cont, one_rq, no_rq):
        if c and c not in candidates: candidates.append(c)
    target = ""
    place, hh, _text = "", {}, ""
    for c in candidates:
        p, h, t = id_holder(root, c)
        if p:
            target, place, hh, _text = c, p, h, t
            break
    if not target: return ""
    other = (hh.get("cwd") or "").strip()
    if not other: return ""
    here = os.path.expanduser(str(cwd or "").strip())
    declared = os.path.expanduser(str(repo or "").strip())
    if declared and os.path.isdir(declared) and not (here and os.path.isdir(here) and _proof.repo_key(here) == _proof.repo_key(declared)):
        here = declared
    here = _explicit_repo(here, target)
    other = _explicit_repo(other, target, _text, hh.get("repo") or "")
    if here and other and _proof.repo_key(other) == _proof.repo_key(here):
        br = _landing_state.git_text(here, "rev-parse", "--abbrev-ref", "HEAD")
        own = br == f"lane/{target}-swarm" or not br.startswith("lane/") or br.startswith(("lane/rv-", "lane/rv2-", "lane/train-", "lane/land-", "lane/landhost-"))
        if not own:
            m2 = re.match(r"lane/(.+)-swarm$", br or "")
            if m2 and _history.CHAIN_RE.sub("", m2[1].removesuffix("-nodiff")) == target: own = True
        if not own and any(_landing_state.git_text(here, "rev-parse", "-q", "--verify", ref)
                           for ref in (f"refs/heads/lane/{target}-swarm", f"refs/archive/lane/{target}-swarm", f"refs/heads/{target}")):
            own = True
        if not own and os.path.basename(os.path.realpath(str(here))).startswith("landhost-"): own = True
        if own: return ""
    return (f"review id {tid} collides with {target} held in {place} (cwd {other}, by {hh.get('by') or 'unknown'}); "
            "rename it or review that job in its repo")


def ask_rid_of(bid, text=""):
    """The ask-row id an ask-step brief works on, from its id (ffq-ask644-1226, bf-873-…) or its opening line."""
    m = re.search(r"(?:ffq-ask|bf-)([A-Za-z0-9]+?)(?:-|$)", bid or "")
    if m and m[1].lower() != "ask": return m[1]
    m = re.search(r"(?im)^open (?:ask|task)(?![a-z])[ ]+([0-9A-Za-z]+)[\s.:]", text or "")
    return m[1] if m else None


def add_brief(bid, text, *, env):
    if env.DRY: return True
    rid = ask_rid_of(bid, text)
    if rid:
        try:
            for r0, _t, _c, line in env.open_rows():
                if str(r0) == str(rid) and (why := ask_step_blocked(rid, line, env=env)):
                    print(f"add: {why}; not queued", file=sys.stderr); return False
        except Exception as exc: logging.getLogger(__name__).debug("ask block check failed: %s", type(exc).__name__)
    R = env.sw.load()
    cwd = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t\r]*$", text)
    if cwd and (skip := unowned(R)) and (skip & set(pathlib.Path(cwd[1]).parts) or repo_name(cwd[1], env=env) in skip): return False   # no work of any kind on code with no live owner
    text = env.routing.redact(text, R)   # a self-improve/backfill brief is written from operator text: never carry a literal key/token
    with tempfile.TemporaryDirectory() as d:
        f = pathlib.Path(d) / f"{bid}.md"; f.write_text(text)
        ok = env.swarm("add", str(f))[0] == 0
        if ok: env._queued.append(bid)
        return ok


def model_loop(st, name, body, now=None, *, env, start_step=LOOP_START, outcome_fn=None):
    """Run a model-calling duty on the converging loop schedule (3 h to 30 d unless start_step names a later first step); no new run while its last run is undecided. outcome_fn may read the run's own evidence before the generic landed/pending/empty answer."""
    now = time.time() if now is None else now
    key = env.loop_key("model", name)
    rec = st.setdefault("model_loops", {}).setdefault(name, {})
    pending = rec.get("pending") or []
    if pending and isinstance(pending[0], list): pending = [i for ids in pending for i in ids]
    outcome, detail = (outcome_fn or env.loop_outcome)(st, pending, now)
    def due_call(outcome, detail=None):
        if start_step:
            return env.loop_due(st, key, outcome, now, detail, start_step=start_step)
        return env.loop_due(st, key, outcome, now, detail)
    due = due_call(outcome, detail)
    if outcome is not None and outcome != "pending": rec["pending"] = []
    urgent = name == "draft" and (env.queued_count(supply=False) < 10 or _floor(env) > 0)   # supply passes, queued first, must not hide a starved ask queue
    if due > now and not urgent:
        lrec = st["loops"][key]
        env.log_line("model_loops", f"{name}: skip next {(due - now) / 3600:.1f}h (step {LOOP_STEPS_H[lrec['step']]:g}h, {lrec.get('outcome') or '-'}; last {rec.get('result') or '-'})")
        return None
    before = _stems(env.ROOT)
    env._queued.clear()
    try: result = body()
    finally: queued = list(env._queued); env._queued.clear()
    ids = list(dict.fromkeys([*queued, *sorted(_stems(env.ROOT) - before)]))
    rec["pending"] = list(dict.fromkeys([*pending, *ids])) if urgent and outcome == "pending" else ids
    rec["result"] = (result or "no model work").replace("\n", " ")[:300]
    # nothing queued (queue full, quota used) spent no tokens: "idle", the clock is left alone so the next tick tries again
    if rec["pending"]: due_call("pending")
    else: st["loops"][key]["outcome"] = "idle"
    lrec = st["loops"][key]
    env.log_line("model_loops", f"{name}: run queued {len(ids)} (step {LOOP_STEPS_H[lrec['step']]:g}h, {lrec.get('outcome')}); {rec['result']}")
    return result


_SAID = {}


def _row_status(env):
    """Reuse the 14-day status scan across rows until the ledger changes."""
    try: s = _history.status_file(env.ROOT).stat(); key = (str(env.ROOT), s.st_mtime_ns, s.st_size)
    except OSError: key = None
    if key is None or _SAID.get("at") != key:
        last, done, noop = {}, [], []
        for r in env.sw.status_rows(14 * 24):
            if len(r) < 4: continue
            if r[2]: last[r[2]] = str(r[3] or "")
            if r[3] in ("noop", "no_work"): noop.append(r)
            if len(r) > 4 and r[3] == "ok" and r[4] == "no-change": done.append(r)
        busy = {j for j, state in last.items() if state.startswith(("held", "start"))}
        _SAID.update(at=key, rows=done, noop=noop, busy=busy)
    return _SAID


def said_done(base, *, env):
    """The row's brief ran and committed nothing: the worker says it is already done. Ask the coordinator, don't brief it again."""
    return next((r for r in _row_status(env)["rows"] if r[2].startswith(base + "-")), None)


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


QUEUE_FLOOR_H = 2


def queue_target(R, *, env):
    """Briefs for about two hours of work (at least slot capacity plus one)."""
    slots = int(settings.get("schedule.total", R))
    try: rate = env.sw.drain_rate(QUEUE_FLOOR_H, env.ROOT) or 0
    except Exception: rate = 0
    return max(slots + 1, int(QUEUE_FLOOR_H * rate))


def lanes_with_room(R, now=None, *, env, rows=None):
    """Lanes with cap room and an idle slot now, free and public-only lanes included (privacy is enforced by the runner)."""
    now = time.time() if now is None else now
    lanes = R.get("lanes") or {}
    if not lanes: return []
    if rows is None:
        try: rows = list(env.sw.status_rows(1))
        except Exception: rows = []
    taken = _stems(env.ROOT, ("taken",)) if getattr(env, "ROOT", None) is not None else set()
    fresh = _history.running(rows, taken)
    try: live = _history._running(env.ROOT, lanes) if getattr(env, "ROOT", None) is not None else {}
    except Exception: live = {}
    running = {ln: max(fresh.get(ln, 0), live.get(ln, 0)) for ln in lanes}
    out = []
    for lane, L in lanes.items():
        try: cap = int(L.get("cap") or 0)
        except (TypeError, ValueError): cap = 0
        if cap <= 0 or running.get(lane, 0) >= cap: continue
        try:
            if env.pool_held(R, lane, rows, now): continue
        except Exception as exc: logging.getLogger(__name__).debug("pool held check failed: %s", type(exc).__name__)
        try: q = env.routing.lane_quota(R, lane, env.ROOT, now)
        except Exception: q = {"held": False, "windows": []}
        if q.get("held"): continue
        win = q.get("windows") or []
        if any(w.get("kind") == "monthly" and w.get("used_pct") is None for w in win): continue
        if any((w.get("used_pct") or 0) >= 98 for w in win): continue
        out.append(lane)
    return out


def queue_floor(R, now=None, *, env):
    """Target briefs when the queue is below about two hours of work and any lane with room is idle; else 0."""
    now = time.time() if now is None else now
    target = queue_target(R, env=env)
    if env.queued_count() >= target: return 0
    return target if lanes_with_room(R, now, env=env) else 0


def intake(*, env):
    """Drafts written by the drafting job: lint each, queue the good ones."""
    good, bad = [], 0
    for f in sorted(env.DRAFTS.glob("*.md")):
        if f.name.startswith("rows-") or time.time() - f.stat().st_mtime < 120: continue
        text = env.read(f).rstrip() + "\n" + env.QUALITY
        bid = f"bf-{re.sub(r'[^a-z0-9]', '', f.stem.lower())}-{time.strftime('%m%d%H%M')}"
        ok = env.swarm("lint-brief", str(f))[0] == 0 and not gated(text.split("\n", 2)[-1].replace(env.QUALITY, "")) and env.add_brief(bid, text.encode()[:2000].decode("utf-8", "ignore"))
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
    """One drafting brief (refill.lane) for the rows that code can't turn into a brief; each row is tried once a week."""
    return (env.model_loop(st, "draft", lambda: env._draft(st, rows)) or "") if gated else env._draft(st, rows)


def _draft(st, rows, *, env):
    done = st.setdefault("drafted", {})
    todo_rows = [r for r in rows if time.time() - done.get(r[0], 0) > 7 * 86400]
    if not todo_rows: return ""
    if blocked := env.draft_slot():
        return ("" if blocked == "active draft" else "; " + blocked)
    config = env.sw.load()
    owners = config.get("site", {}).get("owners", {})
    eligible = sorted({repo for repos in owners.values() for repo in repos} - unowned(config))
    if not eligible: return "; no owned repos for drafting"
    name = "draft-rows-" + time.strftime("%m%d%H%M")
    listing = env.DRAFTS / f"rows-{name}.md"
    if not env.DRY:
        env.DRAFTS.mkdir(parents=True, exist_ok=True); listing.write_text("Eligible repos: " + ", ".join(eligible) + "\n\n" + "\n\n".join(f"{r[0]}: {r[1]}\ncheck: {r[2]}" for r in todo_rows))
    text = (f"cwd: {env.ROOT}\nlane: {settings.effective_lane(settings.get('refill.lane', config))}\nRead {listing}: scan every open row for its repo and runnable check. For bounded code work (under 20 min) in a listed eligible repo you can "
            f"find under {env.WS} or {env.ROOT}, write {env.DRAFTS}/<row id>.md: line 1 'cwd: <absolute repo path>', line 2 'lane: any', then under 1200 bytes: "
            "the one change, the real end-to-end check command (run it once to see that it exists), and 'Last line: REPORT: sha, check, result'. "
            "Skip rows already fixed, needing a person, or only docs/review/cleanup.\nLast line: REPORT: ids written, ids skipped and why.\n")
    if not env.add_brief(name, text): return "; draft job refused"
    done.update({r[0]: time.time() for r in todo_rows})
    return f"; drafting {len(todo_rows)} rows ({name})"


def ask_row_cells(line):
    """Cells of one open-ask row line (ASKS_OPEN join or FLEET raw), best effort."""
    cells = [x.strip() for x in line.split(" | ")] if line.lstrip().startswith(("- [ ]", "|")) else line.split(" | ")
    return [c.strip() for c in cells]


def ask_step_blocked(rid, line, *, env):
    """Why the ask-step filler must not queue ask `rid`: its last attempt was a noop on an unchanged row, or its next
    step belongs to someone else's session. '' when the ask may be queued."""
    rx = re.compile(r"(?<![0-9A-Za-z])(?:asks?)?" + re.escape(str(rid)) + r"(?![0-9A-Za-z])", re.I)
    last_noop = None
    try:
        rows = _row_status(env)["noop"]
    except Exception:
        rows = []
    for r in rows:
        if len(r) > 3 and r[2] != "-" and r[3] in ("noop", "no_work") and rx.search(str(r[2])):
            ep = _history.ts_epoch(str(r[0])) if len(r) > 0 else None
            if ep is not None and (last_noop is None or ep > last_noop): last_noop = ep
    if last_noop is not None:
        changed = 0.0
        for name in ledger_file_names():
            try: changed = max(changed, (env.LEDGER / name).stat().st_mtime)
            except OSError: pass
        if changed <= last_noop + 5:
            return f"ask {rid}: last attempt was noop on an unchanged row"
    if line.lstrip().startswith("- [ ]"): return ""
    cells = ask_row_cells(line)
    owner = cells[3] if len(cells) > 3 else ""
    sess = _history.current_session()
    if sess and owner and owner not in (sess, "-") and owner not in sess and sess not in owner:
        return f"ask {rid}: next step belongs to {owner}, not {sess}"
    return ""


def backfill(st, *, env):
    if not (asks_file() and settings.get("refill.enabled")): return ""
    good, bad = env.intake()
    rec = st.get("model_loops", {}).get("draft", {})
    if good and rec:
        pending = rec.get("pending") or []
        rec["pending"] = list(dict.fromkeys([*(pending[-1] if pending and isinstance(pending[0], list) else pending), *good]))
    q = env.queued_count(supply=False)
    def body():
        limit = _floor(env) or 30
        if q >= limit: return f"queue {q} >= {limit}; drafts queued {len(good)}, rejected {bad}"
        landed, added, direct, vague = env.read(env.landed_file(env.ROOT)), good, [], []
        skipped = {"no runnable check": 0, "no repo": 0, "gated": 0, "already seen": 0, "already passing": 0}
        for rid, title, check, line in env.open_rows():
            blocked = ask_step_blocked(rid, line, env=env)
            if blocked:
                skipped["already seen"] += 1
                continue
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
                    ck = runnable_check(repo, title, check, line)
                    if env.add_brief(bid, env.brief_text(repo, rid, title, ck)): added.append(bid); direct.append(bid)
        tail = (f"skipped {skipped['no runnable check']} no runnable check, {skipped['no repo']} no repo, "
                f"{skipped['gated']} gated, {skipped['already seen']} already seen"
                + (f", {skipped['already passing']} already passing" if skipped["already passing"] else "")) if not direct else f"{len(vague)} rows without repo/check"
        return f"queue {q}; added {', '.join(added) or 'none'}; drafts rejected {bad}; {tail}{env.draft(st, vague, gated=False)}"
    line = env.model_loop(st, "draft", body)
    return line if line is not None else f"queue {q}; drafts queued {len(good)}, rejected {bad}; draft loop not due"


def fillmod(*, env):
    """swarm/fill.py, loaded fresh, pointed at the (test-movable) ROOT."""
    m = env.module("fill_mod", pathlib.Path(__file__).resolve().parents[1] / "fill.py")
    m.ROOT = env.ROOT
    return m


def surge_used(R, now=None, *, env):
    vals = [v for l in settings.lanes_with("billing", R, value="plan") if (v := env.pool_used(R, l, now)) is not None]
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
    names = [os.path.basename(str(p).rstrip("/")) for p in [*(repos.get("public") or []), *(repos.get("safe") or []), *(repos.get("private") or []), *(repos.get("extra_private") or [])]]
    return [n for n in dict.fromkeys(names) if n not in unowned(R)]


def ensure_dirs(root):
    """Create the state directories queue, out and work under root; returns (name, existed, path) rows."""
    rows = []
    for name in ("queue", "out", "work"):
        d = pathlib.Path(root) / name
        had = d.is_dir()
        d.mkdir(parents=True, exist_ok=True)
        rows.append((name, had, d))
    return rows


def settle_sweeps(st, now=None, *, env):
    """Resolve pending sweep loops, sharing one STATUS and landed scan across the batch."""
    now = time.time() if now is None else now
    recs = [(key, rec) for key, rec in list(st.get("loops", {}).items()) if key.startswith("sweep:") and rec.get("pending")]
    if not recs: return []
    scan = loop_scan(env)
    fn = env.loop_outcome
    try:
        params = inspect.signature(fn).parameters.values()
        kw = {"scan": scan} if any(p.name == "scan" or p.kind == p.VAR_KEYWORD for p in params) else {}
    except (TypeError, ValueError): kw = {}
    out = []
    for key, rec in recs:
        outcome, detail = fn(st, rec["pending"], now, **kw)
        env.loop_due(st, key, outcome, now, detail)
        if outcome != "pending": rec["pending"] = []
        out.append(f"{key.split(':', 2)[-1]}={outcome}")
    return out


def sweep_states(st, now=None, *, env):
    """Resolve the last run of every per-repo sweep loop; no model call, so it keeps running while loops back off."""
    return "; ".join(settle_sweeps(st, now, env=env))


def _sweep_pending(st, key, tid, now, *, env):
    rec = st.setdefault("loops", {}).setdefault(key, {"step": LOOP_START, "last": now, "outcome": ""})
    rec["pending"] = list(dict.fromkeys([*(rec.get("pending") or []), tid]))
    rec["result"] = f"queued {tid}"
    env.loop_due(st, key, "pending", now)


def _floor(env):
    """Queue target when the queue is below its floor with an idle lane, else 0."""
    try:
        R = env.sw.load()
        return queue_floor(R if isinstance(R, dict) else {}, env=env)
    except Exception: return 0


def standing_fill(st, *, env):   # no outer loop: it would back every sweep off together
    R = env.sw.load(); below = settings.get("tick.refill_below", R)
    if below <= 0: return ""
    q = env.queued_count(supply=False)
    now = time.time()
    floor = queue_floor(R, now, env=env)
    cheap = env.sw.offpeak_backlog(R, env.jload(env.ROOT / "pauses.json", {}).get("holds", {}), now)
    fm = env.fillmod()
    kinds = [k for k in fm.KIND if k not in fm.skip_kinds(R)]
    repos = env.sweep_repos(R)
    pairs = []
    for off in range(max(len(kinds), len(repos))):
        for i, r in enumerate(repos):
            p = (kinds[(i + off) % len(kinds)], r) if kinds and repos else None
            if p and p not in pairs: pairs.append(p)
    cand = len(pairs)
    if not (q < below or cheap or floor): return f"queue {q} full; gates refused: queue_full={cand}" + _why(pairs, "queue_full")
    if env.DRY: return "dry: would fill"
    settle_sweeps(st, now, env=env)
    pending = lambda k, r: bool((st.get("loops", {}).get(sweep_key(k, r), {}) or {}).get("outcome") == "pending")
    if floor:
        due = [f"{k}:{r}" for k, r in pairs if not pending(k, r)]
    else:
        due = [f"{k}:{r}" for k, r in pairs if env.loop_due(st, sweep_key(k, r), None, now) <= now]
    if not due:
        line = f"queue {q}; sweeps not due; gates refused: due={cand - len(due)}" + _why([p for p in pairs if f"{p[0]}:{p[1]}" not in due], "due")
        return f"queue {q} below floor {floor}; sweeps all pending; gates refused: due={cand}" if floor else line
    before = _stems(env.ROOT, ("queue",))
    found = [f"{k}:{r}" for k, r in pairs
             if (st.get("loops", {}).get(sweep_key(k, r), {}) or {}).get("outcome") == "find"]
    rc, out = env.run(str(env.tool("swarm", env.ROOT)), "fill", env.sw.fill_bucket(now),
                      env=dict(os.environ, SWARM_SWEEP_DUE=",".join(due), SWARM_SWEEP_FOUND=",".join(found),
                               **({"SWARM_SWEEP_FLOOR": "1"} if floor else {})))
    added = sorted(_stems(env.ROOT, ("queue",)) - before)
    if rc == 0:
        for tid in added:
            kind, repo = env.sweep_parts(tid, fm.KIND)
            if kind: env._sweep_pending(st, sweep_key(kind, repo), tid, now)
    env._queued.extend(added)
    if rc != 0: return f"fill failed rc={rc}: {(out or '')[:200]}"
    if added: return f"queued {len(added)}: {', '.join(added)}"
    reason = " | ".join((out or "").strip().splitlines() or ["nothing to fill"])
    return f"queue {q} below floor {floor}; {reason}" if floor else reason


def _why(pairs, gate):
    """One refusal segment per candidate, at most 20, so the ops log line stays bounded."""
    return "".join(f" | refused {k}:{r}: {gate}" for k, r in pairs[:20])


def surge(st, *, env):
    """Surge fill: plan lanes under 50% used, queue under 5, host load under limits.surge_load_per_core -> up to fill.surge_max briefs for public/safe repos."""
    return env.model_loop(st, "surge", lambda: env._surge(st)) or ""


def _surge(st, *, env):
    R = env.sw.load()
    limit = int(settings.get("fill.surge_max", R))
    if limit <= 0: return ""
    used = env.surge_used(R)
    if used is None or used >= 0.5: return ""
    if env.queued_count(supply=False) >= 5: return ""
    if os.getloadavg()[0] >= settings.get("limits.surge_load_per_core", R) * (os.cpu_count() or 1): return ""
    fm = env.fillmod(); fm.CONF = R
    kinds = fm.surge_kinds(R)
    if not kinds: return ""
    repos = R.get("repos") or {}; W = os.path.expanduser(repos.get("workspace") or "")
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
                stem = fit_id("surge-", f"{k}-{id_name(name)}")
                if (allow_done or not env.surge_done(stem)) and fm.fresh(stem, cwd) \
                        and fm.work_exists(k, cwd) and env.loop_due(st, sweep_key(k, name), None, now) <= now:
                    kind = k; break
            if kind: break
        if not kind: continue
        stem = fit_id("surge-", f"{kind}-{id_name(name)}")
        tid = env.next_surge_id(stem)
        text = fm.KIND.get(kind, "")
        ran = fm.finished(stem)
        note = fm.repeat_note(cwd, max(ran)) if ran and kind in ("sec", "supply") else ""
        if env.add_brief(tid, f"cwd: {cwd}\nlane: any\n{text}{note}{fm.TAIL}"):
            added.append(tid); env._sweep_pending(st, sweep_key(kind, name), tid, now)
    return f"surged {len(added)}: {', '.join(added)}" if added else ""


def covered(jid, *, env):
    """A later sandbox attempt (-sbxN) replaced it."""
    if not (m := re.match(r"(.*)-sbx(\d+)", jid)): return False
    later = (re.match(rf"{re.escape(m[1])}-sbx(\d+)", f.stem) for d in ("queue", "taken", "done") for f in (env.ROOT / d).glob(m[1] + "-sbx*.md"))
    return any(n and int(n[1]) > int(m[2]) for n in later)


def _row_age_h(row, now, *, env):
    ep, md, _ = env.sr.row_stamp(row)
    if ep is not None: return max(0.0, (now - ep) / 3600.0)
    if md is None: return None
    t = time.gmtime(now); cur = t.tm_hour * 60 + t.tm_min
    return ((cur - md) % 1440) / 60.0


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


def _allow_nochange_answered_job(env, jid, row, text):
    """True when this noop job's brief allows no change and its report says exactly that: the answer, never retried."""
    lane = row[1] if len(row) > 1 else ""
    lg = _config.tail_bytes(env.ROOT / "out" / f"{jid}.{lane}.log", 6000) if lane else ""
    return _config.allow_nochange_answered(text or "", lg or "")


def _tried_lanes(env):
    """{base id: lanes it already failed on}, as the runner counts them (worker.load_tried), over all of STATUS."""
    tried = {}
    for row in env.sw.status_rows(1e9):
        if _config.failed_attempt(row) or _config.fast_nowork_row(row):
            tried.setdefault(base(row[2]), set()).add(row[1])
    return tried


def _lane_left(R, done_on):
    """True when a lane that has not tried the brief could still take it as lane: any. The kinds lists do not decide that."""
    return any(k not in done_on and not L.get("pinned_only") and (settings.lane(L, "only") in ("", "build") or "build" in settings.only_types(settings.lane(L, "only"))) for k, L in R["lanes"].items())


def requeue(st, *, env):
    """A brief that failed with no later ok runs once more on any lane; a queued brief pinned to a closed lane re-pins; a no-op/stalled job with no follow-up for over 2 h requeues once as <id>-rq on another lane."""
    R, out = env.sw.load(), []
    last = {r[2]: r[3] for r in env.sw.status_rows(6) if len(r) > 3 and r[2] != "-" and (r[3] in ("ok", "dropped") or r[3].startswith("fail"))}
    tried, stuck_text = None, env.read(env.ROOT / "STUCK.md")
    for jid, status in last.items():
        f = env.ROOT / "done" / f"{jid}.md"
        if len(out) >= 3 or status in ("ok", "dropped") or re.search(r"rc=-(9|15)\b", status) or re.search(r"retry|^(rv|cover|docs2?|lint|gaps|slim|perf|edge|audit|bundle|draft)", jid) or not f.exists(): continue
        if env._has_successor(jid) or env.covered(jid) or f"`{jid}`" in stuck_text: continue
        if R.get("lanes"):
            if tried is None: tried = _tried_lanes(env)
            done_on = tried.get(base(jid), set())
            if done_on and not _lane_left(R, done_on):   # no lane would ever take the retry: say so once instead
                env._stuck_line(jid, "-", f"{status}; every lane that could take it has tried it")
                continue
        if env.DRY or env.swarm_run.requeue_once({"id": jid, "file": f}, f"Previous attempt ended {status}; satisfy it before ok.", "any", root=env.ROOT, on_stuck=lambda t, l, w: env._stuck_line(t["id"], l, w)):
            out.append(fit_id("", jid, "-retry"))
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
        if env._has_successor(jid) or f"`{jid}`" in stuck_text: continue
        text = _landing_state.brief_text(env.ROOT, jid, dirs=("done", "taken", "queue"))
        if not text or env.routing.report_only(jid, text): continue
        if noop_row and _allow_nochange_answered_job(env, jid, r, text): continue
        lane, reason = (r[1] if len(r) > 1 else ""), ""
        if not env.brief_work_exists(jid, text):
            cwd = _hdr(text).get("cwd", "")
            if landed_ids is None: landed_ids = _landed_set(env, strip_swarm=True)
            if not noop_row and env.swarm_run.base(jid) not in landed_ids and cwd and not pathlib.Path(cwd).is_dir():   # unfinished work is reported, never dropped in silence
                reason = "; its cwd is gone"
            else: continue
        elif jid.endswith("-rq"): reason = " on retry"
        else:
            if tried is None: tried = _tried_lanes(env)
            if not (nxt := env.routing.retry_lane(R, lane, tried.get(base(jid), ()))):
                reason = "; no other build lane"
        if reason:
            env._stuck_line(jid, lane, f"last state {state} for over 2 h{reason}")
            env._notify_stuck(st, jid, lane, text)
            stale += 1
            continue
        text = env.sr.with_by(text, f"ops_loop:{env.sr.brief_owner(jid, text)}")
        if env.add_brief(fit_id("", jid, "-rq"), env.routing.retry_brief(text, nxt, lane)):
            out.append(fit_id("", jid, "-rq"))
            stale += 1
    return ", ".join(out) or "nothing to requeue"


STATIC_QUEUE_S = 45 * 60
PROPOSE_GAP_S = 24 * 3600

def pinned_watchdog(st, now=None, *, env):
    """A queued brief pinned to a lane with free cap that has not started in 10 min: one bus post to its submitter. A queue static for 45 min: one post naming the gate holding it."""
    now = time.time() if now is None else now
    root, conf = pathlib.Path(env.ROOT), env.sw.load()
    stalls = env.sw.pinned_stalls(conf=conf, now=now, root=root)
    sent = []
    posted = st.get("posted", [])
    for tid, lane, age in stalls:
        key = f"stalled-pinned-{tid}"
        if key in posted: continue
        to = env.sw.submitter_for(tid, _landing_state.brief_text(env.ROOT, tid, dirs=("done", "taken", "queue"))) or _config.site("launcher")
        if to == "unknown": to = _config.site("launcher")
        msg = f"swarm stalled: {tid} queued for {age // 60} min pinned to {lane} with free cap, not started; see swarm status"
        if env.post(st, to, msg, key=key): sent.append(tid)
    q = []
    for p in (root / "queue").glob("*.md"):
        try: q.append((p, p.stat().st_mtime))
        except OSError: pass
    if q:
        oldest, oldest_m = min(q, key=lambda x: x[1])
        starts = []
        for d, pat in (("taken", "*.md"), ("live", "*.start")):
            for p in (root / d).glob(pat):
                try: starts.append(p.stat().st_mtime)
                except OSError: pass
        last = max([oldest_m, *starts])
        if now - last >= STATIC_QUEUE_S:
            key = f"stalled-queue-{oldest.stem}-{int(last)}"
            if key not in posted:
                why = []
                for probe in (lambda: env.sw.host_hold_line(conf, root, len(q)), lambda: env.sw.queue_waits_line(root, "; ".join(why))):
                    try:
                        if (line := probe()): why.append(line)
                    except Exception as exc: logging.getLogger(__name__).debug("queue wait probe failed: %s", type(exc).__name__)
                try:
                    idle = (env.jload(root / "live" / "idle_lanes.json", {}) or {}) if hasattr(env, "jload") else json.loads((root / "live" / "idle_lanes.json").read_text())
                except Exception: idle = {}
                if idle: why.append("idle lanes: " + ", ".join(f"{k} {v.get('why', '')} {max(0, int((now - v.get('since', now)) // 60))}m" for k, v in sorted(idle.items())))
                msg = (f"swarm queue static {int((now - oldest_m) // 60)} min: {len(q)} queued, oldest {oldest.stem}; diagnosis: "
                       + ("; ".join(why) or "no gate reported a reason (check swarm status and runner log)"))
                to = _config.site("launcher")
                if to == "unknown": to = None
                if to and env.post(st, to, msg, key=key): sent.append("queue-static")
    return f"stalls posted: {', '.join(sent)}" if sent else ""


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
    """The row's own check, re-run on the merged default branch. Only this loop's briefs (bf-<id>-) cover a whole row; any other branch naming a row usually landed one part of it."""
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
    return env.edit_ledger(asks_file(), rid, asks) or (fleet_tasks_file() and env.edit_ledger(fleet_tasks_file(), rid, lambda l: l.replace("- [ ]", "- [x]", 1) + f" | {receipt}"))


def fold_duplicates(*, env):
    """Open rows of the asks file with word-for-word the same ask: later ones are folded into the first."""
    first, out = {}, []
    for c in _asks_cells(env.read(env.LEDGER / asks_file())):
        if len(c) < 7 or not c[5].startswith("OPEN"): continue
        rid, words = c[0], " ".join(c[2].lower().split())
        if len(words) < 40 or words.startswith("ops_loop"): continue
        if words not in first: first[words] = rid
        elif env.close_row(rid, f"FOLDED into {first[words]} (same words)"): out.append(f"{rid}->{first[words]}")
    return out


def reconcile(st, *, env):
    if not asks_file(): return ""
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
    dups = list(lint.issues(lint.parse(env.LEDGER / asks_file()))) if lint else []
    env.put("ASKS_PROPOSALS.md", "# Landed work naming an open row (coordinator: does the diff cover the whole ask?)\n| row | branch | sha | file |\n|---|---|---|---|\n"
        + "\n".join(found.values()) + "\n\n## Likely duplicates\n" + "\n".join(dups) + "\n")
    told = set(st.get("proposed", []))
    if (new := [r for r in found if r not in told]) and time.time() - st.get("proposed_at", 0) >= PROPOSE_GAP_S:   # only new rows, gathered: the file holds the full list
        if env.post(st, _config.site("coordinator"), f"ops-loop: new landed work to confirm for rows {', '.join(new)}: swarm/ASKS_PROPOSALS.md"):
            st["proposed"] = sorted(told.union(new))
            st["proposed_at"] = time.time()
    if closed: env.post(st, _config.site("launcher"), f"ops-loop: asks closed on a checked receipt: {', '.join(closed)}")
    return f"closed {', '.join(closed) or 'none'}; folded {', '.join(folded) or 'none'}; {len(found)} to confirm; {len(dups)} likely duplicates"


def _branch_known(repo, name):
    """A branch in the brief's repo: local, origin or archived, by plain name or lane/<name>[-swarm]."""
    return any(_proof.lane_ref(repo, ref) for ref in (
        name, f"lane/{name}", f"lane/{name}-swarm", f"refs/remotes/origin/{name}",
        f"refs/remotes/origin/lane/{name}", f"refs/remotes/origin/lane/{name}-swarm"))


def _landed_equivalent(repo, sha):
    """True when main holds sha's work under a different commit (rewrapped, rebased or squashed)."""
    main = _history.default_branch(repo)
    msha = _proof._rev(repo, main)
    return bool(msha and (_proof.same_tree(repo, main, sha) or _proof.copied(repo, sha, msha)))


def drop(root, tid, why, *, header, place_of, db_path, tidy_reap, repos=(), extra=(), listed=()):
    """Move queued brief `tid` to done/ and write its dropped STATUS row; a job that already ended is just closed. `header` is the brief's parsed header, `place_of` says where an id's brief is now. `listed` names the branches swarm unlanded lists under tid: with no brief at all, those are dropped in dropped.tsv and kept."""
    who = _history.current_session()
    def record():   # the status line, the branch trace and the task row; dropping one round (-r2, -cont) leaves its task open
        _history.append(_history.status_file(root), _history.ts_stamp(), tid, "-", "dropped", why, *([f"by={who}"] if who else []))
        _history.append_dropped(root, branches, why)
        heir = _history.successor_id(why)
        going = any(_task.canonical(p.stem) == tid for p in (root / "taken").glob(f"{tid}-*.md"))
        if tid == _task.canonical(tid) != _task.canonical(heir) and not going:
            try: _task.archive_task(db_path(), tid, why=why, replaced_by=heir or None)
            except sqlite3.Error as e: print(f"warning: task row of {tid} not closed ({e})")
    src, dst = root / "queue" / f"{tid}.md", root / "done" / f"{tid}.md"
    cwd = header.get("cwd", "")
    ok, err, kind, target = _history.validate_why(why, cwd or ".", [f"lane/{tid}-swarm", header.get("branch", ""), header.get("commit", ""), *extra],
                                                  repos=repos, equivalent=_landed_equivalent)
    if not ok: sys.exit("drop: " + err)
    if kind == "landed" and "@" in target: why = "landed:" + target
    if kind in ("dup-of", "superseded-by", "carried-by"):
        rec = _history.latest_rows_all(root, 0).get(target)
        done = (root / "done" / f"{target}.md").exists() or (root / "queue-merged" / f"{target}.md").exists()
        known = target != tid and not (rec and _history.report_outcome(rec) == "fail") and (
            place_of(target) or done or rec or re.fullmatch(r"PR-\d+", target, re.I) or (cwd and _branch_known(cwd, target)))
        if not known: sys.exit(f"drop: {tid}: {kind}:{target} names no live or finished brief, job or branch in {cwd or 'this repo'} (accepted: a job id, an existing local or origin branch, PR-N, or an id with a done/<id>.md or dropped row; if {target} is a brief not queued yet, add it first, then drop)")
    stem = re.sub(r"-(train|rs|fix|land)$", "", tid)
    branches = sorted({f"lane/{tid}-swarm", *(f"lane/{stem}-{s}" for s in ("train", "rs", "fix", "land")),
                       *(f"lane/{p}{x}-swarm" for x in (tid, stem) for p in ("rv-", "rv2-")),
                       *([header["branch"]] if header.get("branch") else []), *extra, *listed})
    if kind in ("dup-of", "superseded-by", "carried-by", "landed") and os.path.isdir(repo := header.get("repo") or cwd):   # the work moved or landed; a reviewer's own fix did not move with it
        for b in [b for b in branches if b.startswith(("lane/rv-", "lane/rv2-")) and b not in (f"lane/{tid}-swarm", *extra) and _proof.unlanded_review_fix(repo, b, _history.default_branch(repo))]:
            branches.remove(b)
            print(f"warning: {b} kept open: it holds review fix commits that are not on the default branch")
    if not src.exists():
        place = place_of(tid)
        if place: sys.exit(f"drop: {tid} is {'running' if place == 'taken' else 'parked'} ({place}/), not queued" + (f"; a running job stops with: swarm cancel {tid} --why '<why>'" if place == "taken" else ""))
        c = _history.latest_rows_all(root, 0).get(tid)
        if not c and not listed: sys.exit(f"drop: no brief {tid} in the queue")
        if c and c[3] == "dropped": sys.exit(f"drop: {tid} already closed")
        record()
        print((f"closed {tid} (already ended {c[3]})" if c else f"dropped {tid} (no brief; swarm unlanded lists its branch, kept)") + _history.ahead_note(_history.ahead_counts(cwd, branches)))
        if kind in ("void", "rejected", "operator", "carried-by"):   # the job is not wanted or carried elsewhere: neither is the brief that continues it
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
        except Exception as exc: logging.getLogger(__name__).debug("tidy reap failed: %s", type(exc).__name__)
    if (chain := _history.CHAIN_RE.sub("", tid)) != tid:
        f = root / "pushed.json"
        if f.exists():
            seen = _landing_state.json_read(f, {})
            if isinstance(seen, dict) and seen.get(chain, {}).get("skipped") == "retry-pending":
                seen.pop(chain, None); tmp = f.with_name(f.name + ".tmp"); tmp.write_text(json.dumps(seen, indent=1) + "\n"); tmp.replace(f)
    print(f"dropped {tid} (done/{dst.name})" + _history.ahead_note(_history.ahead_counts(cwd, branches)))


def cancel(root, tid, why, *, drop_queued, scope_name):
    """Stop a job in any state: a queued brief drops (`drop_queued(tid, why)`), a running one gets a live/ID.cancel marker the runner honours; the scope stops when this host has one, else the marker alone tells the runner."""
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
