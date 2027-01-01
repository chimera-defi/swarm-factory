"""A job's finish and close: git result, WIP, restarts, recovery, stop hooks and close_job for every end (a cancel still uses end_cancelled); runner helpers and state arrive through configure(); never imports the runner."""
import logging
import hashlib, logging, os, pathlib, re, subprocess, threading, time
from swarm.core import config as _config
from swarm.core import paths as _paths
from swarm.core import brief as _brief
from swarm.core import causes as _causes
from swarm.core import history as _history
from swarm.core import pools
from swarm.core import preflight as _preflight
from swarm.core import settings, tools
from swarm.core import task as _task_mod
from swarm.core import telemetry_parse as _telemetry_parse
from swarm.core.landing import state as landing_state
_run = None
def configure(run_module=None):
    global _run, ROOT, OUT, QUEUE, DONE, TAKEN, WORK
    if run_module is not None:
        _run = run_module
        ROOT, OUT, QUEUE, DONE, TAKEN, WORK = run_module.ROOT, run_module.OUT, run_module.QUEUE, run_module.DONE, run_module.TAKEN, run_module.WORK
def log_text(log, out_dir=None, tail=None):
    """Text of a job log (a name under out_dir/OUT, or a path); OpenCode 2 JSONL logs are decoded to their assistant text, '' when missing or unreadable."""
    try: text = _telemetry_parse.oc2_plain((pathlib.Path(out_dir or OUT) / (log or "")).read_text(errors="replace"))
    except (OSError, TypeError): return ""
    return text[-tail:] if tail else text
def reset_tree(path, ref):
    """Drop a job worktree's uncommitted and extra commits back to ref (a leaked key or private report never stays)."""
    _run.git(path, "reset", "--hard", ref); _run.git(path, "clean", "-fdq")
class CommitError(RuntimeError):
    """A worktree commit that could not be made: the work stays staged and dirty."""

COMMIT_S = 900   # a repo's own hooks may run its tests; without an end a stuck one holds the slot for good

def _pre_untracked(task):
    """{path: sha1} of the worktree's untracked files at job start (None when unknown): files that were already there
    before the job began are not the job's own changes and must never ride into its branch unchanged."""
    snap = task.get("untracked0") if isinstance(task, dict) else None
    return snap if isinstance(snap, dict) else None

def _unchanged_pre(path, task):
    """Files now that were already untracked, byte-identical, before the job started (whether still untracked or staged)."""
    pre = _pre_untracked(task)
    if not pre: return []
    out = []
    for p, sha in pre.items():
        if not isinstance(p, str) or not isinstance(sha, str): continue
        try:
            if hashlib.sha1((pathlib.Path(path) / p).read_bytes()).hexdigest() == sha: out.append(p)
        except OSError: continue
    return out

def commit_all(path, task, msg):
    """Stage and commit everything in a job worktree, keeping submodule pins out unless the brief names one.
    Untracked files that predate the job, unchanged, stay out: a job's branch holds only its own changes.
    A repo commit-msg hook (header/trailer rules) rejects this auto message: check pre-commit first, then retry with
    --no-verify so only commit-msg is skipped; a failing pre-commit blocks the commit and raises."""
    add = ["git", "-C", str(path), "add", "-A"]
    keep = _unchanged_pre(path, task)
    if keep:
        add += ["--", ".", *[":(exclude,literal)" + p for p in keep]]
        subprocess.run(["git", "-C", str(path), "reset", "-q", "HEAD", "--", *keep], capture_output=True)   # unstage a pre-existing file the job staged
    subprocess.run(add, capture_output=True)
    if not re.search(r"(?i)\bsubmodule", task.get("brief", "")): unstage_pins(path)
    if subprocess.run(["git", "-C", str(path), "diff", "--cached", "--quiet"], capture_output=True).returncode == 0: return
    env = settings.commit_env(settings.get("git.commit_name"), settings.get("git.commit_email"))
    e = settings.get("git.commit_email")
    cfg = ["-c", f"user.email={e}"] if e else []
    def git(*a):
        try: return landing_state.git_proc(path, *a, text=True, env=env, timeout=COMMIT_S)
        except subprocess.TimeoutExpired: raise CommitError(f"git {next(x for x in a if x in ('commit', 'hook'))} did not end in {COMMIT_S} s (a hook of the repo?)") from None
    r = git(*cfg, "commit", "-m", msg)
    nothing = lambda p: "nothing to commit" in p.stdout.lower() or "nothing added to commit" in p.stdout.lower()
    if r.returncode and not nothing(r):
        h = git("hook", "run", "--ignore-missing", "pre-commit")
        if h.returncode:
            raise CommitError(f"pre-commit failed: {' '.join((h.stderr or h.stdout).split())[:160]}")
        r = git(*cfg, "commit", "--no-verify", "-m", msg)
    if r.returncode and not nothing(r):
        raise CommitError(f"commit failed: {' '.join((r.stderr or r.stdout).split())[:160]}")
def tier_next(plans, i, errors):
    """Next tier index when the plan allows a 429 fallback and errors is a rate limit; 0 when there is none."""
    return i + 1 if plans and i + 1 < len(plans) and plans[i].get("fallback_on_429") and pools.is_429(errors) else 0
def quota_hold(lane, task, qline, label="quota line", box=False):
    """Pause or back off the lane or its gateway for a quota line; the box path files its own hold fields first."""
    provider = pools.LANES[lane][1]; L = pools.R["lanes"].get(lane, {})
    raw = qline or ""; conc = bool(_run.CONCURRENCY.search(raw)) or bool(task.get("conc")); qline = " ".join(raw.split())[:160]
    free = bool(pools.FREE_LIMIT.search(raw))   # a free tier's daily allowance: this lane only, until it resets, never a credit hold
    lane_only = free or _run.quota_lane_only(task, L, lane)
    if box and lane_only: task["lane_hold"] = True
    key = lane if lane_only else (provider or lane); pools.held_at[key] = time.time()
    if conc:
        if not box and task.get("hold"):
            hold = task["hold"]
        else:
            gk = L.get("gateway") or ""; b = pools.conc_backoff.get(gk) or 60
            pools.conc_backoff[gk] = min(300, b * 2); hold = time.time() + b
    else:
        hold = (pools.pool_hold(L, qline) if ("pool" in L or _run.reset_s(qline) is not None or L.get("reset")) else None) if box \
            else (task.get("hold") if task.get("hold") is not None else (pools.pool_hold(L, qline) if (_run.reset_s(qline) is not None or L.get("reset")) else None))
    if free: hold = pools.free_reset(raw)
    elif hold and not pools.long_hold_backed(lane, hold):
        _run.note(lane, "-", f"{provider} quota line not backed by the Go meter: no long hold", qline); hold = None
    cause = "free-limit" if free else "balance-lane" if lane_only else ("concurrency" if conc else "quota")
    if pools.hold_causes.get(key) in pools.BALANCE_CAUSES and time.time() < pools.paused.get(key, 0): cause = pools.hold_causes[key]
    live = ROOT / "live" / lane
    if hold and not conc and not free:   # a named reset only sets the floor: each 429 again, the backoff doubles (reset by a job that starts after it)
        b = pools.backoff[key] = min(7200, pools.backoff.get(key, 450) * 2)
        hold = max(hold, time.time() + b)
    if not hold and time.time() < pools.paused.get(key, 0):
        if box:
            live.unlink(missing_ok=True)
            if _run.pooled(lane) or lane_only: pools.save_pauses()
        return lane_only
    if hold:
        if box: task["hold"] = hold
        paused, detail = max(pools.paused.get(key, 0), hold), f"held until {time.strftime('%m-%d %H:%MZ', time.gmtime(hold))}"
    else:
        b = pools.backoff[key] = min(7200, pools.backoff.get(key, 450) * 2)
        paused = max(pools.paused.get(key, 0), time.time() + b); detail = f"paused {b // 60} min"
    pools.paused[key] = paused; pools.hold_causes[key] = cause; live.unlink(missing_ok=True)
    _run.note(lane, "-", f"{key} {detail}", f"{label}: {qline}")
    pools.save_pauses()
    return lane_only
def activity(path, git=None):
    git = git or _run.git   # a reader outside the runner passes its own
    st = git(path, "status", "--porcelain") or ""
    def mt(line):
        try: return str(int(os.stat(os.path.join(path, line[3:].strip().split(" -> ")[-1])).st_mtime))
        except OSError: return None
    return "\n".join([git(path, "rev-parse", "HEAD") or "", st] + [x for l in st.splitlines() if (x := mt(l))])
def search_hint(L):
    if not L.get("search") or not tools.of(L).checkout: return ""
    return f"\nWeb search (use it when a fact is not in the repo): {_run.tool('swarm')} search QUERY. Put no code or private names in the query."
def _git(path, *a, env=None, inp=None):
    """Pass commit input and environment through and let launch errors propagate."""
    from swarm.core.landing import state as landing_state
    return landing_state.git_proc(path, *a, text=True, input=inp, env=env)

# One canonical model trailer per swarm commit. A commit that already carries one canonical trailer keeps it,
# so a -cont job does not re-attribute an earlier lane's work.
TRAILER_LINE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*:[ \t]*\S")

def _trailer_block(lines, add=None):
    """Collapse blank lines inside the trailing trailer block and optionally append one trailer to it, so trailers stay one block."""
    i = len(lines)
    while i > 0 and (TRAILER_LINE.match(lines[i - 1]) or not lines[i - 1].strip()): i -= 1
    block = [l for l in lines[i:] if l.strip()]
    if not block: return lines + (["", add] if add else [])
    return lines[:i] + ([""] if i else []) + block + ([add] if add else [])

def _model_words(lanes):
    """Words by which a co-author line names an agent and not a person: the tools, and what the lanes' models, labels and trailers are called."""
    words = set(tools.names())
    for L in lanes.values():
        names = [L.get("label"), L.get("trailer"), L.get("model"), *L.get("trailer_by_model", {}), *L.get("trailer_by_model", {}).values()]
        words |= {w.lower() for n in names if n for w in re.findall(r"[A-Za-z]{3,}", str(n).split("<")[0].split("/")[-1])[:1]}
    return re.compile("noreply@" + "".join(rf"|\b{re.escape(w)}\b" for w in sorted(words)), re.I)

def fix_message(msg, mine, canon, agents=re.compile("noreply@", re.I)):
    """The message with one co-author line for the model; lines that match agents go, a person's stay."""
    lines = [l for l in msg.rstrip("\n").split("\n") if not l.startswith("Claude-Session:")]
    co = [l for l in lines if l.lower().startswith("co-authored-by:")]
    if len(co) == 1 and co[0].split(":", 1)[1].strip() in canon: return "\n".join(_trailer_block(lines)) + "\n"
    lines = [l for l in lines if not (l.lower().startswith("co-authored-by:") and agents.search(l.split(":", 1)[1]))]
    return "\n".join(_trailer_block("\n".join(lines).rstrip("\n").split("\n"), "Co-Authored-By: " + mine)) + "\n"

def rewrite_trailers(path, base, mine, lanes):
    """Rebuild base..HEAD with commit-tree (author/committer kept), preserving merge parents; the worktree and index are untouched, so no stash is needed."""
    canon = {v["trailer"] for v in lanes.values() if "trailer" in v} | {t for v in lanes.values() for t in v.get("trailer_by_model", {}).values()}
    agents = _model_words(lanes)
    base = _git(path, "merge-base", base, "HEAD").stdout.strip() or base   # base may be a newer main than the branch forked from: parenting on it would revert main
    mapped, parent = {}, base
    lines = _git(path, "rev-list", "--reverse", "--topo-order", "--parents", f"{base}..HEAD").stdout.splitlines()
    for line in lines:
        sha, *parents = line.split()
        ps = []
        for p in parents or [base]:
            ps.append(mapped.get(p, p))   # a parent outside the range stays: moved onto a newer main, the commit's old tree would undo main
        ps = list(dict.fromkeys(ps)) or [base]
        msg = _git(path, "log", "-1", "--format=%B", sha).stdout
        meta = _git(path, "log", "-1", "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI", sha).stdout.rstrip("\n").split("\0")
        env = {"PATH": "/usr/bin:/bin", "GIT_AUTHOR_NAME": meta[0], "GIT_AUTHOR_EMAIL": meta[1], "GIT_AUTHOR_DATE": meta[2], "GIT_COMMITTER_NAME": meta[3], "GIT_COMMITTER_EMAIL": meta[4], "GIT_COMMITTER_DATE": meta[5]}
        r = _git(path, "commit-tree", f"{sha}^{{tree}}", *[a for p in ps for a in ("-p", p)], env=env, inp=fix_message(msg, mine, canon, agents))
        if r.returncode: return False
        mapped[sha] = parent = r.stdout.strip()
    if lines and parent != base: _git(path, "update-ref", "HEAD", parent)
    return True


def used_model(lane, task):
    """Model id the lane actually ran (per-model lanes use the brief's valid `model:` line) and its commit trailer."""
    L = pools.R["lanes"][lane]; m = L.get("model") or lane
    if "trailer_by_model" in L and (not tools.of(L).any_model or not L.get("model")):
        dm = task.get("opts", {}).get("model", ""); m = dm if dm in L["trailer_by_model"] else m
        return m, L["trailer_by_model"].get(m)
    return m, L.get("trailer")
def _submitter(task):
    try: to = _run.telemetry.submitter(task["id"], task.get("brief", ""))
    except Exception: to = ""
    return to if to and to != "unknown" else _config.site("launcher")
def _post_stuck(task, key, text, resolve=False):
    to = _submitter(task)
    if resolve: to = _run.recipient.resolve(_run.done_push.recorded_of(task["id"], _run.base(task["id"])), f"cwd: {task.get('cwd', '')}\n{task.get('brief', '')}", to)
    if _run.BUS: cmd = ["python3", _run.BUS, "post", "--idempotency-key", key, "--sender", "swarm-run", "--recipient", _run.recipient.bus_recipient(to), "--kind", "report", "--summary", text[:900], *_run.recipient.meta_evidence_args("swarm-run")]
    else: cmd = settings.alert_cmd(key, text[:900])
    if not cmd: return
    try: _run.recipient.run_notice(cmd, capture_output=True, text=True, timeout=30)
    except Exception as exc: logging.getLogger(__name__).debug("notice send failed: %s", type(exc).__name__)
def notify_stuck_owner(task, lane):
    """One bus line to the brief's owner after a second no-op (idempotency key: once per brief base)."""
    _post_stuck(task, f"noop-stuck-{_run.base(task['id'])}", f"swarm STUCK: {task['id']} no-op twice (last lane {lane}); see swarm/STUCK.md", resolve=True)
def resolver_src(task):
    m = re.search(r"(?:rebase on fresh main: )?resolve conflicts of (lane/\S+) onto \S+", task.get("brief") or "")
    return f"lane/{t}-rs" if (t := _run.rebase.tid(m[1]) if m else None) else None
def point_resolver_src(top, src, wt):
    if old := _run.git(top, "rev-parse", "-q", "--verify", src): _run.git(top, "update-ref", f"refs/swarm-rebased/{src}", old)
    w = _run.branch_worktree(top, src)
    if w and _run.owns_worktree(w) and not _run.git(w, "status", "--porcelain"): _run.git(w, "checkout", "-q", "--detach")
    return _run.git(wt, "branch", "-f", src, "HEAD") is not None
def _preflight_brief(task):
    """The job's full brief text, so headers (paths:, preflight:) reach the pre-flight parser."""
    try:
        f = task.get("file")
        if f and pathlib.Path(f).exists(): return pathlib.Path(f).read_text(errors="replace")
    except (OSError, TypeError): pass
    return f"cwd: {task.get('cwd', '')}\nlane: any\n{task.get('brief') or ''}"


def _preflight_job(task, tree, lane, ok):
    """Canary pre-flight for an ok build with a git worktree; returns the receipt record, or None when ineligible.
    Never raises: an error or timeout inside pre-flight counts as passed and is recorded."""
    if not ok or not tree or len(tree) < 4: return None
    tid = str(task.get("id") or ""); base_tid = _paths.CHAIN.sub("", tid)
    if base_tid.startswith(("rv", "split-", "scan-", "plan-")): return None
    brief = _preflight_brief(task)
    opts = task.get("opts") or {}
    header = opts.get("preflight")
    if header is None:
        try: header = _brief.parse_headers(brief)[0].get("preflight")
        except Exception: header = None
    mode = _preflight._mode_value(header) if header is not None else _preflight.preflight_mode()
    if mode == "off": return None
    try: kind = _run.telemetry.brief_type(base_tid, task.get("brief") or brief)
    except Exception: kind = ""
    if kind != "build": return None
    if task.get("reported_nochange"): return None
    if (_config.report_only(base_tid, brief) or _config.brief_allows_nochange(brief)
            or _config.WRITES_NOTHING.search(brief) or _config.REPORT_ONLY_TEXT.search(brief)): return None
    repos = _preflight.preflight_repos()
    top = tree[0] if tree else task.get("cwd") or ""
    if repos and os.path.basename(os.path.normpath(os.path.realpath(str(top)))) not in repos: return None
    arm = _preflight.arm_for(base_tid, _preflight.preflight_share())
    if arm == "control":
        return {"mode": mode, "arm": "control", "ok": True, "failed": [], "repaired": False, "elapsed_s": 0.0}
    already = _preflight.repair_used(brief) or _preflight.repair_used(task.get("brief") or "")
    started = time.monotonic()
    try:
        result = _preflight.run_preflight(str(tree[1]), str(tree[3]), brief, timeout_s=30)
        passed = bool(result.ok)
        failed = list(dict.fromkeys(f.check for f in result.findings if getattr(f, "severity", "error") == "error")) if not passed else []
        prompt = _preflight.format_repair_prompt(result) if not passed else ""
        elapsed = round(float(getattr(result, "elapsed_s", 0.0) or (time.monotonic() - started)), 3)
        record = {"mode": mode, "arm": "on", "ok": passed, "failed": failed, "repaired": bool(already and passed), "elapsed_s": elapsed}
    except Exception as e:
        record = {"mode": mode, "arm": "on", "ok": True, "failed": [], "repaired": False, "elapsed_s": round(time.monotonic() - started, 3), "error": type(e).__name__}
        prompt = ""; passed = True
    if mode == "enforce" and not passed:
        check = failed[0] if failed else "unknown"
        task["_preflight_gate"] = {"check": check, "prompt": prompt, "already": already, "marker": _preflight.REPAIR_MARKER}
    return record


def receipt(task, tree, lane=None, state="ok"):
    """What actually landed in git. Empty worktrees are removed; successful jobs with a substantive diff get a review."""
    tid = task["id"]; state = task.get("state", state); ok = state is True or state == "ok"; pp = OUT / f"{tid}.patch"
    if not tree:
        if pp.exists(): return f"no branch, applied live patch={pp}"
        brief = task.get("brief") or ""
        if not brief:
            try: brief = _preflight_brief(task)
            except Exception: brief = ""
        try: kind = _run.telemetry.brief_type(tid, brief) if brief else ""
        except Exception: kind = ""
        readonly = kind in ("scan", "plan", "review") or bool(brief and (_config.report_only(tid, brief) or _config.WRITES_NOTHING.search(brief)))
        return "no branch, read-only" if readonly else "no branch, applied live"
    top, path, branch, base = tree; o = task.get("opts", {})
    raw = _run.git(path, "rev-list", "--count", f"{base}..HEAD"); ahead = int(raw) if raw and raw.isdigit() else 0; n = str(ahead) if raw and raw.isdigit() else "?"
    status = _run.git(path, "status", "--porcelain")
    dirty = len((status or "").splitlines()); refs = task.get("box_refs")
    brought = f"branches={len(refs)} {','.join(refs)}" if refs else ""
    moved = ahead > 0
    try:
        pf = _preflight_job(task, tree, lane, ok)
        if pf is not None: task["preflight"] = pf
    except Exception as exc: logging.getLogger(__name__).debug("preflight job failed: %s", type(exc).__name__)
    if n == "0" and status == "":
        if _run.owns_worktree(path) and not task.get("kept") and not task.get("_preflight_gate") and (not ok or not (o.get("output") or o.get("check"))):
            _run.git(top, "worktree", "remove", str(path)); _run.git(top, "branch", "-d", branch)
        return brought or "no-change"
    model = ""
    if lane and moved:
        model, tr = used_model(lane, task)
        if tr: rewrite_trailers(path, base, tr, pools.R["lanes"])
        _run.note_shas(tid, lane, base, _run.git(path, "rev-parse", "HEAD"))
    if ok and moved and (src := resolver_src(task)):
        try: point_resolver_src(top, src, path)
        except Exception as exc: logging.getLogger(__name__).debug("resolver src point failed: %s", type(exc).__name__)
    if ok and moved and not task.get("_preflight_gate") and not tid.startswith("rv") and (tid.startswith("landhost-") or o.get("review") not in ("none", "owner")) and _run.reviewable_diff(path, base, tid=tid):
        _run.queue_branch_review(_paths.job_of(ROOT, tid), path, branch, top, spawn_by_line(task))
    return f"commits={n} sha={_run.git(path, 'rev-parse', '--short', 'HEAD')} dirty={dirty}" + (f" model={model}" if model else "") + (f" patch={pp}" if pp.exists() else "") + (f" {brought}" if brought else "")
def status_rows():
    return [r.cells for r in _history.rows(_history.status_file(ROOT))]
def restart_stopped(job, rows=None):
    for c in reversed(status_rows() if rows is None else rows):
        if len(c) <= 4 or c[2] != job: continue
        if c[3] == "stopped": return c[4] in ("requeued", "cont queued")
        if c[3] in ("ok", "noop", "oom") or c[3].startswith("fail"): return False
    return False
def fail_cause_of(cells):
    try:
        cause = _telemetry_parse.classify(cells[3], cells[4] if len(cells) > 4 else "", log_text(cells[6] if len(cells) > 6 else "", tail=2000), cells[2] if len(cells) > 2 else "")[0]
    except Exception: cause = cells[3] if len(cells) > 3 else ""
    sha = re.search(r"sha=([0-9a-f]+)", cells[4] if len(cells) > 4 else "")
    return cause, (sha[1] if sha else "")
def cont_capped(task, current=None, rows=None):
    """True when another -cont must not be queued: depth past 3 non-restart -cont segments, or the same fail_cause twice with an unchanged sha."""
    tid = task["id"]; b = _run.base(tid); rows = status_rows() if rows is None else rows; sources, t = [], tid or ""
    while (m := re.search(r"(-cont|-retry|-rq)$", t)):
        if m.group(1) == "-cont": sources.append(t[:m.start()])
        t = t[:m.start()]
    if len(sources) - sum(1 for j in sources if restart_stopped(j, rows)) >= 3: return True
    if current: rows.append(current)
    prev = None
    for c in rows:
        if len(c) <= 4 or _run.base(c[2]) != b: continue
        if c[3] == "ok": prev = None; continue
        if c[3] == "stopped": continue
        if c[3].startswith("fail") or c[3] == "oom":
            if prev is not None and (fc := (fail_cause_of(prev), fail_cause_of(c)))[0] == fc[1] and fc[0][0] and fc[0][1]: return True
            prev = c
    return False
def unstage_pins(path):
    raw = subprocess.run(["git", "-C", path, "diff", "--cached", "--raw", "--ignore-submodules=none"], capture_output=True, text=True).stdout
    pins = [l.split("\t", 1)[1] for l in raw.splitlines() if l.startswith(":160000 160000 ")]
    if pins: subprocess.run(["git", "-C", path, "reset", "-q", "HEAD", "--", *pins], capture_output=True)
OOM_HINT = "The last run was killed at the job memory cap: stream or sample large inputs, never load a whole data set or transcript store, and run a narrow test selection.\n"
def park_brief(src):
    if not src: return
    src = pathlib.Path(src)
    try:
        parked = ROOT / "queue-parked"; parked.mkdir(exist_ok=True)
        dest = parked / src.name
        src.rename(dest if not dest.exists() else parked / f"{src.stem}.{time.time_ns()}.md")
    except OSError as e: _run.note("-", src.stem, "park failed", str(e)[:160])


def save_wip(lane, task, tree, why, rc=None, *, resume=True):
    """WIP-commit a dirty worktree and queue <id>-cont.md so the rerun builds on it; capped chains park instead."""
    tid = task["id"]; path, branch, base = tree[1], tree[2], tree[3]; b = _run.base(tid)
    rows = (_run.git(path, "status", "--porcelain", "-z", "--untracked-files=all") or "").split("\0")
    keep = set(_unchanged_pre(path, task))
    dirty = False
    for rec in rows:
        if len(rec) < 4 or rec[2] != " ": continue
        if rec[:2] in ("??", "A ") and rec[3:] in keep: continue
        dirty = True; break
    ahead = _run.git(path, "rev-list", "--count", f"{base}..HEAD") or "0"
    if dirty: commit_all(path, task, f"WIP: {why}"); _run.note(lane, tid, "WIP committed", why)
    if not resume or not (dirty or ahead != "0"): return None
    prio = tier_line(task); o = dict(task.get("opts", {})); rows = status_rows()
    if rc == 124 and any(len(c) > 3 and c[3] == "fail rc=124" and _run.base(c[2]) == b for c in rows): o["timeout"] = str(2 * pools.R["lanes"][lane]["time_limit_s"])
    par = f"parallel: {o['parallel']}\n" if o.get("parallel") in ("yes", "no") else ""
    if out := o.get("output"):
        p = os.path.realpath(os.path.expanduser(out)); wt = os.path.realpath(path) if path else ""
        if wt and os.path.isabs(os.path.expanduser(out)) and p.startswith(wt + os.sep):
            o["output"] = os.path.join(tree[0], os.path.relpath(p, wt))
    keep = "".join(f"{k}: {o[k]}\n" for k in ("output", "check", "review", "campaign", "campaign_from", "timeout", "media", "privacy") if o.get(k))
    if o.get("where") == "host": keep = "where: host\n" + (f"host_why: {o['host_why']}\n" if o.get("host_why") else "") + keep
    if o.get("worktree") or o.get("branch"): keep = f"worktree: {pathlib.Path(path).name}\nbranch: {branch}\n" + keep
    cont_cwd = task["cwd"]; top = _run.git(cont_cwd, "rev-parse", "--show-toplevel"); owner = _run.repo_root(cont_cwd) if top else ""
    if top and owner and os.path.realpath(top) == os.path.realpath(cont_cwd) and os.path.realpath(owner) != os.path.realpath(cont_cwd): cont_cwd = owner
    current = None
    if rc is not None:
        sha = _run.git(path, "rev-parse", "--short", "HEAD") or ""; count = _run.git(path, "rev-list", "--count", f"{base}..HEAD") or ahead
        current = ["", lane, tid, f"fail rc={rc}", f"commits={count} sha={sha}", "", f"{tid}.{lane}.log"]
    if cont_capped(task, current, rows):
        state = f"fail rc={rc}" if rc else (why or "fail"); src = pathlib.Path(task["file"]) if task.get("file") else None
        park_brief(src)
        _run.stuck(task, lane, state, f"{tid}.{lane}.log")
        _post_stuck(task, f"contcap-{b}", f"swarm STUCK: {tid} continuation capped (last lane {lane}, {state}); see swarm/STUCK.md")
        task["parked_cont"] = True; return False
    oom_hint = OOM_HINT if rc in (-9, 137) else ""
    _run.queue_brief(QUEUE / f"{_paths.fit_id('', tid, '-cont')}.md", f"cwd: {cont_cwd}\nlane: any\n{spawn_by_line(task)}{par}{prio}{keep}Continue {tid}: your worktree already holds the commits and WIP of {branch} (git log, git status); do not restart from scratch. Finish the brief, run the tests and commit.\n{oom_hint}Original brief:\n{original_brief(task['brief'])}")
def original_brief(b):
    while b.startswith("Continue ") and "\nOriginal brief:\n" in b: b = b.split("\nOriginal brief:\n", 1)[1]
    return b.strip("\n") + "\n"
def _record_states(task):
    try:
        from swarm.core.landing import archive as _ar
        _ar.finish_branches(ROOT, task)
    except Exception as exc:
        logging.getLogger(__name__).warning("branch state job=%s failed: %s", task.get("id"), type(exc).__name__)


def close_job(lane, task, state, detail="-", log="-", start=None, end=None, *, row=True, row_state=None, row_detail=None,
              row_extra=(), duration=False, gate=None, settle=False, receipt=True, receipt_result=None, receipt_detail=None,
              task_state=None, task_detail=None, clean_empty=False, before_move=None, move_to=None):
    """The one end of a job (ok, no commit, failed, quota, stopped, restart): STATUS row, gate, receipt, task attempt, brief move.
    Every end records the state of the branches this job created (open with owner, landed, archived with a reason)."""
    end = end if end is not None else time.time(); tid = task["id"]; t0 = start if start is not None else end
    if state == "cancelled":
        if receipt and start is not None: _run._emit_receipt(lane, task, "cancelled", _run.scrub(str(detail)), start, end, log)
        if task_state is not False: _run._task_end(lane, task, "cancelled", detail, t0, end)
        _run.end_cancelled(lane, task); _record_states(task); return None, "cancelled"
    why = gate() if gate else None; result = why or state   # before the row: a job whose gate fails is never stored as ok
    if why: detail = " ".join(x for x in (str(detail), (task.get("check_tail") or "")[:160]) if x)
    elif task.get("check_base_failed"):
        detail = " ".join(x for x in ("check failed on the base too", "" if detail in (None, "", "-") else str(detail), (task.get("check_base_failed") or "")[:160]) if x)
    if row:
        cells = [why or row_state or state, row_detail if row_detail is not None else detail] + (list(row_extra) if row_extra else [f"{int(end - t0)}s", log] if duration else [])
        _run.note(lane, tid, *cells)
    if settle and not why: SETTLED.add(tid)
    if receipt and start is not None: _run._emit_receipt(lane, task, receipt_result or result, _run.scrub(str(receipt_detail if receipt_detail is not None else (why or detail))), start, end, log)
    if task_state is not False: _run._task_end(lane, task, task_state if task_state is not None else result, task_detail if task_detail is not None else (why or detail), t0, end)
    if clean_empty and not why and clean_empty.startswith(("no-change", "branches=")) and (tree := task.get("tree")) and _run.owns_worktree(tree[1]) and pathlib.Path(tree[1]).exists() \
            and getattr(_run, "_only_build_ignored", lambda p: True)(tree[1]) and not _run.git(tree[1], "status", "--porcelain") and _run.git(tree[1], "rev-list", "--count", f"{tree[3]}..HEAD") == "0":
        _run.git(tree[0], "worktree", "remove", str(tree[1])); _run.git(tree[0], "branch", "-d", tree[2])
    if (tree := task.get("tree")) and not task.get("kept") and not task.get("_preflight_gate"):
        release = getattr(_run, "release_finished_worktree", None)
        if release: release(tree[0], tree[1], tree[2])
    if before_move: before_move()
    if move_to is not None: _run.move(task["file"], move_to)
    _record_states(task)
    return why, result
def restart_row(lane, task, tree):
    tid = task["id"]; parked = task.get("parked_cont"); cont = (QUEUE / f"{_paths.fit_id('', tid, '-cont')}.md").exists() and not parked
    n = (_run.git(tree[1], "rev-list", "--count", f"{tree[3]}..HEAD") or "0") if tree else "0"; pp = OUT / f"{tid}.patch"
    saved = " ".join(([f"commits={n}"] if n != "0" else []) + ([f"patch={pp}"] if pp.exists() else []))
    box = ((f" box={_run.BOXED[tid]}" + (f" provider={task['box_provider']}" if task.get("box_provider") else "")) if tid in _run.BOXED else "") + (f" age={int(time.time() - task['t_start'])}s" if task.get("t_start") else "")
    why = "; ".join((["runner stopped"] if pools.STOPPING[0] else []) + ([m] if (m := _run.missing_output_detail(task)) else []))
    reason = "parked cont cap" if parked else ("cont queued" if cont else "requeued"); target = None if parked else (DONE if cont else QUEUE)
    close_job(lane, task, "stopped", reason, row_extra=(f"saved: {saved or 'none'}{box}" + (f" ({why})" if why else ""),), receipt=False, task_state=False, move_to=target)
_stop_lock = threading.Lock()
def stop_job(lane, task, tree):
    with _stop_lock:   # one owner: a job's own thread and the service stop may both arrive here
        if task.get("_stopped"): return
        task["_stopped"] = True
    if _run.cancel_requested(task["id"]):
        close_job(lane, task, "cancelled", "-", start=task.get("t_start"), receipt=bool(task.get("t_start"))); return
    try:
        if tree: save_wip(lane, task, tree, "service stopped, continue")
    except CommitError as e:
        close_job(lane, task, "fail commit", str(e)[:160], receipt=False, move_to=DONE); return
    except Exception as e: _run.note(lane, task["id"], "stop save failed", str(e)[:120])
    restart_row(lane, task, tree)
def on_term(sig, frame):
    """SIGTERM/SIGINT: take no more briefs. The saving is stop_all(), run by the stop watch: a signal handler must not wait."""
    pools.STOPPING[0] = True
STOP_S = 45   # for all jobs together; the service manager kills the runner a little later (TimeoutStopSec)
def stop_all(budget=None):
    """Save every running job's work at the same time, kill its group, exit 0. A save past the budget is left to recover_taken() at the next start."""
    def end_job(p, lane, task, tree):
        try: _run.kill_job(p, _run.job_unit(lane, task))
        except ProcessLookupError: pass
        try: p.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired): pass
        _run.reap_job(task["id"])
        stop_job(lane, task, tree)
    def end_session(lane, task, tree, name):
        if _run.keeps_session(task):
            close_job(lane, task, "stopped", "session kept", receipt=False, task_state=False, move_to=DONE); return
        _run.recipient.run_notice([_run.CRSS, "reap", name, "--force"], strict=True, capture_output=True); stop_job(lane, task, tree)
    jobs = [(end_job, x) for x in list(_run.live)] + [(end_session, x) for x in list(_run.SESSIONS.values())]
    end = time.time() + (STOP_S if budget is None else budget); saves = {}
    for work, args in jobs:
        task = next(a for a in args if isinstance(a, dict)); th = saves[task["id"]] = threading.Thread(target=work, args=args, daemon=True); th.start()
    for th in saves.values(): th.join(max(0, end - time.time()))
    late = {tid for tid, th in saves.items() if th.is_alive()}
    for tid in late: _run.note("-", tid, "stop save late", "its brief stays in taken/ until the next start")
    try: recover_taken(late)
    except Exception as e: _run.note("-", "-", "stop recover failed", str(e)[:120])
    os._exit(0)
def stop_watch():
    while not pools.STOPPING[0]: time.sleep(0.2)
    stop_all()
SETTLED = set()
def recover_taken(skip=()):
    """Briefs left in taken/ by a hard kill or reboot, or missing after a graceful stop: keep dirty/committed work as a cont, else return the brief."""
    rows = status_rows()
    while rows and len(rows[-1]) > 3 and rows[-1][3] in ("stopped", "WIP committed", "stop save failed", "move failed"):
        r = rows.pop(); tid = r[2]; src = DONE / f"{tid}.md"; names = (f"{tid}.md", f"{_paths.fit_id('', tid, '-cont')}.md", f"{_paths.fit_id('', _run.base(tid), '-cont')}.md")
        if r[3] != "stopped" or len(r) <= 4 or r[4] not in ("requeued", "cont queued") or any((d / n).exists() for d in (QUEUE, TAKEN) for n in names): continue
        try:
            if src.exists(): (QUEUE / f"{tid}.md").write_text(src.read_text())
        except OSError as e: _run.note(r[1], tid, "recover failed", str(e)[:80]); continue
        close_job(r[1], {"id": tid}, "dropped_on_restart", "restored from done" if src.exists() else "done brief missing", receipt=False, task_state=False)
    lanes = {r[2]: r[1] for r in status_rows() if len(r) > 3 and r[3] == "start"}
    for f in TAKEN.glob("*.md"):
        tid = f.stem
        if tid in skip: continue
        if _run.cancel_requested(tid):
            close_job(lanes.get(tid, "-"), {"id": tid, "file": f}, "cancelled", "-", receipt=False, task_state=False); continue
        if tid in SETTLED: _run.move(f, DONE); continue
        if _run.box_record(tid): continue   # its box still runs it: reattach_boxes() takes it over at the next start
        task, tree = {"id": tid}, None
        try:
            text = f.read_text(); headers, brief = _brief.parse_headers(text); cwd = headers["cwd"]; opts = _brief.options(headers)
            path, top = WORK / (opts.get("worktree") or tid), _run.git(cwd, "rev-parse", "--show-toplevel")
            tree = (top, str(path), opts.get("branch") or f"lane/{tid}-swarm", _run.git(top, "rev-parse", "HEAD")) if top and path.exists() else None
            task = {"id": tid, "cwd": cwd, "brief": brief, "opts": opts, "file": f}
            if _run.keeps_session(task) and _run.session_live(opts.get("session")):
                close_job("-", task, "stopped", "session kept", receipt=False, task_state=False, move_to=DONE); continue
            if tree: save_wip("any", task, tree, "recovered after restart, continue")
        except CommitError as e:
            close_job(lanes.get(tid, "-"), task, "fail commit", str(e)[:160], receipt=False, move_to=DONE); continue
        except Exception as e: _run.note("-", tid, "recover failed", str(e)[:80])
        restart_row(lanes.get(tid, "-"), task, tree)
def _task_db():
    return _run.telemetry.db_path(ROOT)

def _task_project(task):
    cwd = task.get("cwd") or ""
    try: return _run.repo_root(cwd) if cwd else ""
    except Exception: return cwd

def _iso_ts(epoch):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(epoch)) if epoch else None

def _task_open(lane, task):
    tid = task.get("id") or ""
    try:
        branch = (task.get("opts") or {}).get("branch") or f"lane/{tid}-swarm"; db = _task_db()
        _task_mod.open_task(db, tid, project=_task_project(task), kind=_run.telemetry.brief_type(tid, task.get("brief") or ""),
                            ask=task.get("brief"), owner=spawn_owner(task), branch=branch)
        _task_mod.set_step(db, tid, "running")
    except Exception as e:
        try: _run.note("-", tid or "-", "task row skipped", f"{type(e).__name__}: {e}"[:160])
        except OSError: pass

_TASK_STEPS = {"ok": "built", "reviewed": "done", "no_work": "done", "no-change": "done",
               "requeued": "queued", "outage": "queued", "quota": "queued", "subq_over": "queued", "stopped": "queued", "cancelled": "cancelled"}
def _task_step(state):
    s = str(state)
    return "queued" if s.startswith("held") else _TASK_STEPS.get(s, "failed")
def _task_end(lane, task, state, detail, start, end):
    tid = task.get("id") or ""
    if state == "ok" and str(detail).startswith(("no-change", "no branch")): state = "no-change"
    try:
        step = _task_step(state); db = _task_db()
        _task_mod.record_attempt(db, tid, lane=lane, model=task.get("model_eff"),
                                 where_ran="box" if task.get("box_only") or task.get("box_id") else "host",
                                 start=_iso_ts(start), end=_iso_ts(end), result=str(state),
                                 cause="" if step in ("built", "done") else _causes.classify_error(f"{state} {detail}", rc=1),
                                 receipt_path=str(OUT / f"{tid}.json"))
        _task_mod.set_step(db, tid, step)
    except Exception as e:
        try: _run.note("-", tid or "-", "task row skipped", f"{type(e).__name__}: {e}"[:160])
        except OSError: pass

def tier_line(task):
    o = task.get("opts", {}); t, p = o.get("tier"), o.get("priority")
    return (f"tier: {t}\n" if t else "") + (f"priority: {p}\n" if p else "")

def spawn_owner(task):
    try: text = pathlib.Path(task.get("file")).read_text(errors="replace")
    except (OSError, TypeError): text = ""
    return _run.sr.brief_owner(task.get("id", ""), text or task.get("brief", ""), (task.get("opts") or {}).get("by"))

def spawn_by_line(task):
    return f"by: run:{spawn_owner(task)}\n"

def orig_header_lines(orig, skip=()):
    try: text = (DONE / f"{orig}.md").read_text(errors="replace")
    except OSError: return ""
    headers, _body = _brief.parse_headers(text)
    out, seen = [], set(skip) | {"cwd", "lane"}
    for k, v in headers.items():
        key = "priority" if k == "pri" else k
        if key not in seen: seen.add(key); out.append(f"{k}: {v}\n")
    return "".join(out)

def split_done(task, lane, state, log):
    orig = _run.base(task["id"]).removeprefix("split-")
    try: parts = [p.strip() for p in _run.BLOCK.findall(_run.ANSI.sub("", _telemetry_parse.oc2_plain((OUT / log).read_text(errors="replace"))))][-2:]
    except OSError: parts = []
    if len(parts) < 2 or not all(parts):
        _run.stuck({**task, "id": orig}, lane, "fail split wrote no two briefs", log); return
    why = task["brief"].split("(last: ", 1)[-1].split(")", 1)[0]
    gen = spawn_by_line(task) + tier_line(task)
    hdr = orig_header_lines(orig, set(_brief.parse_headers(gen)[0]))
    for i, p in enumerate(parts, 1):
        _run.queue_brief(QUEUE / f"{_paths.fit_id('', orig, f'-s{i}')}.md", f"cwd: {task['cwd']}\nlane: any\n{gen}{hdr}Split from {orig}, which failed twice (last: {why}).\n{p[:1000]}\n")
    _run.note(lane, task["id"], "split-done", f"queued {orig}-s1 {orig}-s2")
