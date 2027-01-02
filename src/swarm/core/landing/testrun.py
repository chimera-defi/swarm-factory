"""Merge-train test running: pick a command for a branch, run it on the host or in an Agent37 box, batch ready branches into one stack, and keep the tested rows in train.json current. swarm.app injects the names this one may not import and forwards every moved name back."""
import logging
import concurrent.futures, contextlib, shlex, tempfile
import os, pathlib, re, shutil, subprocess, threading, time

from swarm.core import history
from swarm.core import pools, settings
from swarm.core.config import GIT_CACHE, _forget_pass_refs
from swarm.core.landing import proof, ready, restack, state as landing_state
from swarm.core.landing.resolve import _git, _review_branches, _review_refs, _run, _take_review_commits   # the train's git helpers, one copy in the package
from swarm.core.boxcmd import _uv_pytest, box_cmd
from swarm.core.landing.testcmd import _tests_for
from swarm.core.paths import ROOT

# Set by swarm.app; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}                                            # routing.load
_A37 = None                                                           # the flat sandbox_a37 module (a box job's backend)
_JOB = None                                                           # boxes.job, which prepares and runs a box job
_SSH = None                                                           # boxes.ssh, the flat-cost ssh box backend
_WORKTREE = lambda *a, **k: None                                      # branch._worktree
_LANDED_SKIP = lambda *a, **k: False                                  # branch._landed_skip
_STALE_BASE = lambda *a, **k: None                                    # branch._stale_base
_SET = lambda st, branch, **kw: st.setdefault("branches", {}).setdefault(branch, {}).update(kw)   # branch._set
_BASE_TID = lambda tid: tid or ""                                     # branch._base_tid

_HOST_SLOTS = None   # lazy: how many landing tests may run on this host at once; the lock serialized every host fallback
GRACE_S = 300   # seconds beyond landing.test_timeout_s that a box may go without progress (a slow upload/boot/test keeps beating): then free the box, not tested
_TOOL_DIRS = ("~/.local/bin",)   # every install's per-user tool dir; the others are the ~/.../bin folders that site.usual_places names

def _tool_dirs():
    """The per-user tool dirs, which the service PATH does not carry, that exist: the configured ones first."""
    places = settings.get("site.usual_places") or []
    if isinstance(places, str): places = [places]   # one folder written as a string, not a list
    named = re.findall(r"~/[\w./-]+/bin\b", " ".join(p for p in places if isinstance(p, str)))
    dirs = [d for d in named if d not in _TOOL_DIRS] + list(_TOOL_DIRS)
    return [str(d) for d in (pathlib.Path(os.path.expanduser(p)) for p in dict.fromkeys(dirs)) if d.is_dir()]

def _tool_path(base=None):
    """The PATH a check gets: the per-user tool dirs that exist first, then the inherited PATH."""
    parts = _tool_dirs()
    base = os.environ.get("PATH", "") if base is None else base
    return os.pathsep.join(parts + ([base] if base else []))

def _tool_env():
    env = dict(os.environ); env["PATH"] = _tool_path(env.get("PATH", "")); return env

def _tool_env_key():
    """Changes when a test run's tool dirs change, so a cached test failure from the old PATH is run once more."""
    return ",".join(_tool_dirs())

def _limit(cap=None):
    limit = settings.get("landing.test_timeout_s")
    return min(limit, cap) if cap else limit   # cap: what is left of a merge-train pass budget, never above the setting

def _cut(cap):
    """True when the pass-budget cap is the binding test wait, so a timeout is the budget's cut, not a test verdict."""
    return bool(cap) and _limit(cap) == cap

def _train_has_lane_commits(repo, main, train, candidate, fork):
    base = fork or _git(repo, "merge-base", main, candidate) or main
    lane = set(_git(repo, "log", "--no-merges", "--format=%s", f"{base}..{candidate}").splitlines())
    return bool(lane and (train_c := set(_git(repo, "log", "--no-merges", "--format=%s", f"{main}..{train}").splitlines())) and lane & train_c)

class _AnyOverlap(set):
    """Overlaps every change; the overlap reads as the reason held here."""
    def __and__(self, other): return set(self)
    __rand__ = __and__

def _dirty_tracked(wt):
    r = landing_state.run_git(wt, "status", "--porcelain", "--untracked-files=no", "-z", timeout=60)
    if r is None or r.returncode: return _AnyOverlap({"?status-unavailable"})
    if _git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"): return _AnyOverlap({"?merge-in-progress"})   # git would refuse ours, and our --abort would drop theirs
    entries, paths, i = r.stdout.split("\0"), set(), 0
    while i < len(entries):
        e = entries[i]; i += 1
        if len(e) < 3: continue
        paths.add(e[3:])
        if e[0] in "RC" and i < len(entries): paths.add(entries[i]); i += 1
    return paths

def _main_worktree(repo, main):
    cur = None
    for line in _git(repo, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "): cur = line[9:]
        elif line.strip() == f"branch refs/heads/{main}" and cur: return pathlib.Path(cur)
    return None

def _sandbox_enabled():
    try: return "agent37" in ((_ROUTING_LOAD().get("sandbox") or {}).get("provider") or []) and bool(_A37.available())
    except Exception: return False
def _ssh_test_enabled(wt):
    try: return _SSH is not None and _SSH.available() and _SSH.allowed(wt) and (proof.repo_key(wt) != proof.repo_key(ROOT) or bool(((_ROUTING_LOAD().get("sandbox") or {}).get("ssh") or {}).get("test_root", False)))   # sandbox.ssh.deny never reaches the ssh box; own suite behind test_root (default off)
    except Exception: return False

def _box_setup(cmd, wt, backend):
    branches = () if not re.search(r"\bgit\b", cmd) else tuple(dict.fromkeys([b for b in ("main", "master") if subprocess.run(["git", "-C", str(wt), "show-ref", "--verify", "--quiet", f"refs/heads/{b}"], capture_output=True).returncode == 0] + [b for b in [subprocess.run(["git", "-C", str(wt), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()] if b]))
    _stop = _ROUTING_LOAD()["schedule"].get("load_stop", os.cpu_count()); prepared = _JOB.prepare(str(wt), backend, branches=branches, history=bool(branches), load_stop=_stop, other_running=lambda: any((ROOT / "live").glob("*.start")))
    return branches, prepared

_box_cmd = box_cmd

_FAILED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")
_BUN_FAIL_LINE = re.compile(r"^(?:\(fail\)|✗)\s+(.+)$")
_TEST_VERDICT = re.compile(
    r"(?m)(?:^(?:FAILED|ERROR)\s+\S"
    r"|^\(fail\)\s"
    r"|^\s*\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?|pass|fail|skip|todo)\b"
    r"|\b\d+\s+(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)\b"
    r"|\bRan \d+ tests?\b)"
)
_EPILOGUE_LINE = re.compile(r"^(?:box-(?:resources|speed|tokens)\b|sandbox\s+\S+\s+box\s+rc=)")

def _has_test_verdict(text):
    """True when the output carries a real pytest or bun test verdict (a FAILED/ERROR id, count line or bun failure), not only runner trailer."""
    return bool(_TEST_VERDICT.search(text or ""))

def _result_tail(text, rc):
    """The last meaningful result line, skipping the box wrapper's box-resources/box-speed/box-tokens epilogue."""
    lines = [l.strip() for l in (text or "").strip().splitlines() if l.strip()]
    meaningful = [l for l in lines if not _EPILOGUE_LINE.match(l)]
    last = (meaningful or lines or [f"rc={rc}"])[-1]
    return last[-200:]

def _failed_lines(text, cap=8):
    """The pytest short-summary FAILED/ERROR ids and bun (fail) lines, capped, so the note names the tests, not only the count line."""
    seen = []
    for line in text.splitlines():
        s = line.strip()
        m = _FAILED_LINE.match(s) or _BUN_FAIL_LINE.match(s)
        name = m.group(1).strip() if m else ""
        if name and name not in seen:
            seen.append(name)
            if len(seen) >= cap: break
    return ("; FAILED " + " ".join(seen)) if seen else ""

def _box_verdict(rc, text):
    lines = text.strip().splitlines(); gap = next((x for x in lines if "No module named" in x), None) if rc else None   # pytest ends on a count: the missing module is further up
    tail = gap[-200:] if gap else _result_tail(text, rc)
    return rc == 0, (tail if rc == 0 else tail + _failed_lines(text))

def _run_tests_ssh(cmd, wt, cap=None):
    if not _SSH.take_slot(): raise RuntimeError("ssh box pool full")   # full pool falls through to the next provider
    did = prepared = None
    try:
        branches, prepared = _box_setup(cmd, wt, _SSH); did = _SSH.create("merge-train")   # no repo mirror grant for test runs
        rc, text, _, _ = _JOB.run_job(did, "train", str(wt), _box_cmd(cmd, wt), "", _limit(cap), backend=_SSH, branches=branches, include_setup=False, history=bool(branches), collect_patch=False, snapshot=prepared)
        ok, tail = _box_verdict(rc, text)
        return (None if rc == 124 and _cut(cap) else ok), tail
    finally:
        for clean in (lambda: did and _SSH.cleanup(did), lambda: prepared and prepared["snap"].cleanup()):   # a lease is not recorded in the train process, so always clean it up; one failed cleanup does not skip the other
            try: clean()
            except Exception as exc: logging.getLogger(__name__).debug("sandbox cleanup failed: %s", type(exc).__name__)
        _SSH.release_slot()

def _remote_cmd(wt):
    """The remote test command: the configured landing.remote_tests_cmd, else boxrun for the swarm's own repo when it is installed."""
    conf = settings.get("landing.remote_tests_cmd")
    if conf: return list(conf)
    root_repo = proof.repo_key(wt) == proof.repo_key(ROOT)
    return ["boxrun", "{dir}", "{cmd}"] if root_repo and shutil.which("boxrun") else []

def _run_tests_remote(cmd, wt, cap=None):
    """landing.remote_tests_cmd: it exits as the test did, 124 on a timeout; 2, 3, 75, 126, 127 and signals mean it could not run the test."""
    argv, limit = [str(a).replace("{dir}", str(wt)).replace("{cmd}", _box_cmd(cmd, wt)) for a in _remote_cmd(wt)], _limit(cap)
    argv = [re.sub(r"(?<=BOXRUN_TIMEOUT=)\d+", str(int(limit)), a) for a in argv]   # the box kill matches the test limit, not a fixed 900 s cut before the verdict
    try: r = subprocess.run(argv, capture_output=True, text=True, timeout=limit + GRACE_S, env=_tool_env())   # a full machine falls back to the host
    except subprocess.TimeoutExpired: raise RuntimeError("remote test transport timeout")
    out = r.stderr + r.stdout; tail = _result_tail(out, r.returncode)
    if not r.returncode: return True, tail
    if r.returncode == 124: return None, f"box test timeout {limit} s"
    if r.returncode == 75:
        # the box was busy or just unreachable: boxrun's own word is "run here or retry", so try once more
        # before the host fallback burns the pass serially; a slot freed since the first call is caught here
        try: r = subprocess.run(argv, capture_output=True, text=True, timeout=limit + GRACE_S, env=_tool_env())
        except subprocess.TimeoutExpired: raise RuntimeError("remote test transport timeout")
        out = r.stderr + r.stdout; tail = _result_tail(out, r.returncode)
        if not r.returncode: return True, tail
        if r.returncode == 124: return None, f"box test timeout {limit} s"
    if r.returncode in (2, 3, 75, 126, 127) or r.returncode >= 128:
        why = (r.stderr.strip().splitlines() or [""])[-1][:160] or f"rc {r.returncode}"
        raise RuntimeError(f"remote tests unavailable (rc {r.returncode}): {why}")
    return False, tail + _failed_lines(out)

def _run_tests_sandbox(cmd, wt, cap=None):
    did = prepared = None
    try:
        branches, prepared = _box_setup(cmd, wt, _A37); did = _A37.create("merge-train"); box_cmd = _box_cmd(cmd, wt)
        orig_direct, res = _A37.DIRECT, {}
        def _job():
            try: res["ok"] = _JOB.run_job(did, "train", str(wt), box_cmd, "", _limit(cap), backend=_A37, branches=branches, include_setup=False, history=bool(branches), collect_patch=False, snapshot=prepared)
            except BaseException as e: res["err"] = e
        try:
            _A37.DIRECT = min(orig_direct, 200_000)
            active = getattr(_A37, "ACTIVE", None)
            if active is not None: active[did] = time.time()
            t = threading.Thread(target=_job, daemon=True); t.start(); started, stall = time.time(), _limit(cap) + GRACE_S
            while t.is_alive():
                t.join(min(0.05, max(0.005, stall / 10)))
                if not t.is_alive(): break
                last = active.get(did, started) if active is not None else started
                if time.time() - max(started, last) >= stall:
                    try: _A37.delete(did)
                    except Exception as exc: logging.getLogger(__name__).debug("sandbox delete failed: %s", type(exc).__name__)
                    return None, f"box test no progress for {stall} s (not tested)"
            if "err" in res: raise res["err"]
            rc, text, _, _ = res["ok"]
        finally:
            _A37.DIRECT = orig_direct
    except Exception:
        if prepared: prepared["snap"].cleanup()
        if did:
            try: _A37.delete(did)
            except Exception as exc: logging.getLogger(__name__).debug("sandbox delete failed: %s", type(exc).__name__)
        raise
    try: _A37.release(did)
    except Exception:
        try: _A37.delete(did)
        except Exception as exc: logging.getLogger(__name__).debug("sandbox delete failed: %s", type(exc).__name__)
    ok, tail = _box_verdict(rc, text)
    return (None if rc == 124 and _cut(cap) else ok), tail

def _host_slots():
    """How many landing tests may run on this host at once; boxes run apart, so the lock only ever serialized the fallback."""
    global _HOST_SLOTS
    if _HOST_SLOTS is None:
        n = int(settings.get("landing.host_parallel") or 1) or 1
        _HOST_SLOTS = threading.Semaphore(max(1, n))
    return _HOST_SLOTS

def _run_tests_host(cmd, wt, cap=None):
    limit = _limit(cap)
    try:
        with _host_slots(): r = subprocess.run(cmd, shell=True, cwd=str(wt), capture_output=True, text=True, timeout=limit, env=_tool_env())
    except subprocess.TimeoutExpired: return (None if _cut(cap) else False), f"timeout {limit} s"
    lines = (r.stdout + r.stderr).strip().splitlines()
    tail = lines[-1][-200:] if lines else f"rc={r.returncode}"
    return r.returncode == 0, (tail if r.returncode == 0 else tail + _failed_lines(r.stdout + r.stderr))

def _sandbox_drain():
    try:
        if _A37.POOL: _A37._pool_drain()
    except Exception as exc: logging.getLogger(__name__).debug("sandbox pool drain failed: %s", type(exc).__name__)

def _box_gap(note):
    """A failure that says the box lacks a module, tool or git ref; the host's word (marked) is final.
    Only the note's leading quoted command is dropped (never the result tail): a check's own
    `echo "... command not found"` is not a gap, but a quoted gap in the output still is."""
    result = re.sub(r"^(FAIL|NOT TESTED) `[^`]*`", r"\1", note or "")
    return bool(re.search(r"No module named|No such file or directory|command not found|git <command>|unknown revision|bad revision|Unable to find lockfile", result)) and "(host)" not in result

def _run_tests(cmd, wt, cap=None):
    start = time.monotonic()
    ok, tail = _run_tests_where(cmd, wt, cap)
    GIT_CACHE.clear()   # a test may move refs behind the pass (a commit, a verdict): reads after it must be live, not the pass's cache
    _forget_pass_refs(wt)   # the pass ref view too, not only the argv cache
    print(f"testrun: {pathlib.Path(wt).name} {time.monotonic() - start:.0f}s {'pass' if ok else 'no answer' if ok is None else 'fail'}", flush=True)   # where a pass's time goes
    return ok, tail

def _run_tests_where(cmd, wt, cap=None):
    box = ""   # a real box failure is kept beside the host's verdict
    confirm = None   # only the failed files are rechecked on the host, never another full suite
    root_repo, remote = proof.repo_key(wt) == proof.repo_key(ROOT), _remote_cmd(wt)
    test_cmd = re.search(r"(?i)\bpytest\b|\b(?:forge|bun|npm|yarn|pnpm|cargo|go|make)\s+test\b|\bctest\b", cmd)
    for name, enabled, run in (("ssh", _ssh_test_enabled(wt), _run_tests_ssh), ("remote", root_repo and remote and shutil.which(remote[0]), _run_tests_remote), ("sandbox", _sandbox_enabled() and not root_repo, _run_tests_sandbox)):   # ssh first, then the remote command for our own repo, then a rented box
        if not enabled: continue
        try:
            ok, tail = run(cmd, wt, cap)
            if ok is None: return None, tail
            if ok: return ok, tail   # a box failure is confirmed here: boxes fail tests the host passes
            if not _box_gap(tail):
                if test_cmd and not _has_test_verdict(tail):
                    failed = f"{name} runner failed: no test verdict: {tail}"
                    print(f"testrun: {failed}; falling back", flush=True)
                    box = f"{box}; {failed}"
                    continue
                files = _red_files(tail)
                narrow = _narrow(cmd, files)
                if not narrow:
                    if test_cmd: return False, tail   # already narrow, or no file named: the box failure itself is the verdict
                    box = f"{box}; box: {tail}"   # a syntax or diff check is cheap enough for the host's word and may depend on host tools
                    continue
                box = f"{box}; box: {tail}"
                confirm = narrow
                break
        except Exception as e:
            first = (str(e).strip().splitlines() or [""])[0]
            try: first = pools.scrub(first)[:160]
            except Exception: first = first[:160]
            failed = f"{name} runner failed: {type(e).__name__}: {first}"
            print(f"testrun: {failed}; falling back", flush=True)   # the journal keeps it even when the host tests then pass
            box = f"{box}; {failed}"
    ok, tail = _run_tests_host(confirm or cmd, wt, cap)
    if ok and confirm: return ok, f"{tail} (host files){box}"
    return ok, tail if ok else f"{tail} (host){box}"   # the host's word first: callers read how it starts

def _row_cell(line):
    """First cell of a markdown table row, or None for a header, separator or prose line."""
    s = line.strip()
    if not (s.startswith("|") and s.count("|") >= 2): return None
    cell = s.split("|")[1].strip()
    if not cell or set(cell) <= {"-", ":"} or cell.lower() in ("requirement / feature", "requirement"): return None
    return cell

def _dedupe_requirements(wt, repo, current, incoming):
    """One row per first cell in the requirements file: the incoming branch's row wins (union merges append it last)."""
    p = pathlib.Path(wt) / current
    if p.is_symlink() or not p.resolve().is_relative_to(pathlib.Path(wt).resolve()): return False
    try: lines = p.read_text().splitlines(keepends=True)
    except OSError: return False
    cells = [c for l in lines if (c := _row_cell(l))]
    dup = {c for c in cells if cells.count(c) > 1}
    if not dup: return False
    inc = {}
    for l in _git(repo, "show", f"{incoming}:{current}").splitlines():
        if (c := _row_cell(l)): inc[c] = l
    # A review may have replaced the builder's row. Never restore text absent from the train.
    present = {l.rstrip("\n") for l in lines}
    kept, out = set(), []
    for l in reversed(lines):   # last occurrence first: the incoming side of a union merge is appended last
        c = _row_cell(l)
        if c and c in dup:
            if c in kept: continue
            kept.add(c)
            if inc.get(c) in present: l = inc[c] + ("\n" if l.endswith("\n") else "")
        out.append(l)
    out.reverse()
    if out == lines: return False
    p.write_text("".join(out)); return True

def _red_files(tail):
    """The test files a red run names (its FAILED/ERROR ids), sorted."""
    return sorted({x.split("::")[0] for x in re.findall(r"(?:FAILED|ERROR) (\S+)", tail)})

def _narrow(cmd, files):
    """The stack's pytest command with its `tests` directory argument swapped for the named files, or None when it has no such argument."""
    return cmd.replace(" tests ", " " + " ".join(shlex.quote(f) for f in files) + " ", 1) if files and " tests " in cmd else None

def _side_by_side(repo, wt, jobs, run_probe, unlocked, red, workers):
    """Test each (head, cmd) on its own detached worktree at the same time; returns [(ok, tail)] in order."""
    parent = pathlib.Path(wt).parent; parent.mkdir(parents=True, exist_ok=True)
    dirs = []
    for i, (head, cmd) in enumerate(jobs):
        d = pathlib.Path(tempfile.mkdtemp(prefix=f".{pathlib.Path(wt).name}-probe-{i}-", dir=str(parent))) / "wt"
        if _run(repo, "worktree", "add", "-q", "--detach", str(d), head)[0]:
            shutil.rmtree(d.parent, ignore_errors=True); dirs.append(None)
        else: dirs.append(d)
    from swarm.core.config import _PASS_GIT_ID, _PASS_GIT_TTL as ttl_cv
    pid, ttl = _PASS_GIT_ID.get(), ttl_cv.get()
    view = proof.pass_view()
    def one(i):
        if dirs[i] is None: return None, ""
        if pid is not None and ttl:
            _PASS_GIT_ID.set(pid); ttl_cv.set(ttl)
        if view is not None:
            proof._PASS_REFS.set(view)
        head, cmd = jobs[i]
        if _git(dirs[i], "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"):
            return None, ""
        ok, tail = run_probe(dirs[i], cmd, red0_copy)
        if _git(dirs[i], "rev-parse", "HEAD") != head: return None, "the test command moved HEAD"
        return ok, tail
    red0_copy = list(red)
    try:
        with unlocked():
            with concurrent.futures.ThreadPoolExecutor(max(1, min(workers, len(jobs)))) as pool:
                results = list(pool.map(one, range(len(jobs))))
    finally:
        for d in dirs:
            if d is not None:
                _run(repo, "worktree", "remove", "--force", str(d))
                shutil.rmtree(d.parent, ignore_errors=True)
    return results

def _test_against(sl, n, wt, repo, run_probe, unlocked, red):
    if _run(wt, "checkout", "-q", "--detach", sl[n - 1][1])[0] or _git(wt, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"): return None, ""
    cmd = " && ".join(dict.fromkeys(c for _, _, c, *_ in sl[:n]))
    with unlocked():
        ok, tail = run_probe(wt, cmd, red)
    if ok is None or not ok and tail.startswith("timeout") or _git(wt, "rev-parse", "HEAD") != sl[n - 1][1]: return None, tail
    return ok, tail

def _batch_green(root, repo, wt, main, st, ready, limit, tests, name, deadline, conflicts=None, unlocked=contextlib.nullcontext, req_file="", untested_sources=None, run_tests=None, workers=1):
    """Merge READY branches into one stack and test it once; a red stack is halved to its longest green start.
    Returns (branches in stack order, {tree of each: whether a test ran on that very tree}); a branch outside it, or whose tree differs later, gets its own test.
    Review fix commits are applied before the test, so a branch whose tree a review changed stacks instead of waiting for its own run.
    With workers > 1 a red stack's branches are tested on their own trees side by side, then the green ones as one stack in order."""
    run_tests = run_tests or _run_tests
    stack, ran, base = [], set(), _git(repo, "rev-parse", main)
    if limit < 2 or len(ready) < 2 or _WORKTREE(repo, wt, base): return [], {}
    size = st.setdefault("stack_max", {})   # repo -> stack size: halved when a stack's test gave no answer (timeout), doubled when it passed whole
    limit = min(limit, size.get(name, limit))
    def fixes(branch, job_tid, ref):
        """Apply the review's code commits and keep one requirements row: False when a fix does not apply here."""
        reviews = _review_branches(repo, root, job_tid)
        if reviews and _take_review_commits(repo, wt, reviews, ref, main, branch, _review_refs(repo, root, job_tid)): return False
        return not req_file or not _dedupe_requirements(wt, repo, req_file, ref) or _run(wt, "commit", "-qam", f"Keep one row per requirement in {req_file}")[0] == 0
    meta = []
    for branch, job_tid, _, _ in ready:
        if len(stack) >= limit: break   # skip branches that conflict with main or the stack; later clean ones still fill it
        v = st["branches"].get(branch, {})
        ref = _candidate(repo, v, branch)
        if untested_sources is not None:
            candidate = ref
            ref = _git(repo, "rev-parse", "--verify", candidate)
            if not ref or (v.get("state") == "tested" and v.get("src") == ref and v.get("base") == base and not v.get("rv")):
                continue
            untested_sources[branch] = candidate, ref, base
        if v.get("state") not in (None, "", "tested", "main-moved") or _run(repo, "merge-base", "--is-ancestor", ref, main)[0] == 0 \
                or _LANDED_SKIP(root, repo, main, branch, job_tid) or _STALE_BASE(repo, main, ref): continue
        prev = _git(wt, "rev-parse", "HEAD")
        if _run(wt, "merge", "--no-ff", "-q", "-m", f"stack {branch}", ref)[0]:
            if conflicts is not None: conflicts.add(branch)
            _run(wt, "merge", "--abort"); continue
        if not fixes(branch, job_tid, ref):   # a fix that does not apply in this stack: this branch gets its own run
            _run(wt, "reset", "-q", "--hard", prev); continue
        head = _git(wt, "rev-parse", "HEAD")
        stack.append((branch, head, _tests_for(repo, wt, prev, head, tests, name)))   # each step's own command: one without tests keeps its syntax check
        meta.append((branch, job_tid, ref))
    red = []   # the test files the last red run named: a probe reruns those first, and a red one costs no full run
    def run_probe(worktree, cmd, red0):
        narrow = _narrow(cmd, red0)
        if narrow:
            ok, tail = run_tests(narrow, worktree)
            if ok is None: return None, tail   # no answer (pass budget cut): do not start a second wait
            if ok is False and not tail.startswith("timeout") and not _red_files(tail): ok, tail = (None, "")
            if ok is not False or tail.startswith("timeout"): ok, tail = run_tests(cmd, worktree)   # a named file still red refuses the probe; else the full suite decides
        else:
            ok, tail = run_tests(cmd, worktree)
        return ok, tail
    def test(n):
        if _run(wt, "checkout", "-q", "--detach", stack[n - 1][1])[0] or _git(wt, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"): return None
        cmd = " && ".join(dict.fromkeys(c for _, _, c in stack[:n]))
        with unlocked():
            ok, tail = run_probe(wt, cmd, red)
        if ok is None or not ok and tail.startswith("timeout") or _git(wt, "rev-parse", "HEAD") != stack[n - 1][1]: return None   # no answer, or the command moved off what it tested
        if ok: ran.add(_git(repo, "rev-parse", f"{stack[n - 1][1]}^{{tree}}"))
        else: red[:] = _red_files(tail)
        return ok
    def parallel_red():
        """A red stack with workers > 1: test every member on its own tree side by side, then the green ones as one stack in order."""
        def build(pairs, cumulative=True):
            out = []
            _run(wt, "checkout", "-q", "--detach", base)
            for branch, job_tid, ref in pairs:
                if not cumulative: _run(wt, "checkout", "-q", "--detach", base)
                prev = _git(wt, "rev-parse", "HEAD")
                if _run(wt, "merge", "--no-ff", "-q", "-m", f"stack {branch}", ref)[0]:
                    _run(wt, "merge", "--abort"); break
                if not fixes(branch, job_tid, ref):
                    _run(wt, "reset", "-q", "--hard", prev); break
                head = _git(wt, "rev-parse", "HEAD")
                out.append((branch, head, _tests_for(repo, wt, prev, head, tests, name), (job_tid, ref)))
            _run(wt, "checkout", "-q", "--detach", base)
            return out
        solo = build(meta, cumulative=False)
        if not solo: return [], {}
        results = _side_by_side(repo, wt, [(h, c) for _, h, c, _ in solo], run_probe, unlocked, red, workers)
        green = [(b, h, t, r) for (b, h, c, (t, r)), (ok, _) in zip(solo, results) if ok is True]
        if not green: return [], {}
        if len(green) == 1:
            b, h, _, _ = green[0]
            return [b], {_git(repo, "rev-parse", f"{h}^{{tree}}"): True}
        combined = build([(b, t, r) for b, h, t, r in green])
        if not combined: return [], {}
        def trees(sl, last):
            lt = _git(repo, "rev-parse", f"{last}^{{tree}}")
            return {t: t == lt for _, h, _, _ in sl if (t := _git(repo, "rev-parse", f"{h}^{{tree}}"))}
        ok, tail = _test_against(combined, len(combined), wt, repo, run_probe, unlocked, red)
        if ok is True:
            return [b for b, _, _, _ in combined], trees(combined, combined[-1][1])
        if ok is None: return [], {}
        red[:] = _red_files(tail)
        good, bad, n = 1, len(combined), (1 + len(combined)) // 2
        while bad - good > 1 and time.monotonic() < deadline:
            ok2, tail2 = _test_against(combined, n, wt, repo, run_probe, unlocked, red)
            if ok2 is None: break
            if ok2: good = n
            else: bad = n; red[:] = _red_files(tail2)
            n = (good + bad) // 2
        if good: return [b for b, _, _, _ in combined[:good]], trees(combined[:good], combined[good - 1][1])
        return [], {}
    good, bad, n = 0, len(stack) + 1, len(stack)
    while len(stack) > 1 and bad - good > 1 and (n == len(stack) or time.monotonic() < deadline):
        ok = test(n)
        if ok is None or ok and n == len(stack): size[name] = max(2, len(stack) * 2 if ok else len(stack) // 2)
        if ok is None: break
        if not ok and n == len(stack) and workers > 1 and time.monotonic() < deadline:
            branches, trees = parallel_red()
            if branches: return branches, trees
            good = 0; break
        good, bad = (n, bad) if ok else (good, n); n = (good + bad) // 2
    _run(wt, "checkout", "-q", "--detach", base)
    return [b for b, _, _ in stack[:good]], {t: t in ran for _, h, _ in stack[:good] if (t := _git(repo, "rev-parse", f"{h}^{{tree}}"))}

def _candidate(repo, brst, branch):
    """The recorded resolver output, only while the parent tip is the one it was made for."""
    c = brst.get("candidate")
    if c and c != branch and brst.get("res_tip") == _git(repo, "rev-parse", branch) and _git(repo, "rev-parse", "--verify", "-q", c): return c
    return branch

def _tested_tids(branch, v):
    tids = []
    for k in ("tid", "review_tid"):
        if (t := v.get(k)) and (t := _BASE_TID(str(t))) and t not in tids: tids.append(t)
    if branch.startswith("lane/") and (t := _BASE_TID(restack.tid(branch))) and t not in tids: tids.append(t)
    return tids

def _tested_verdicts(root, branch, v):
    return [x for tid in _tested_tids(branch, v) for p in ("rv", "rv2") for x in ready.verdict(p, tid, root=root).split(",") if x != "none"]

def _refresh_tested(root, st, only_repo=None, only_branch=None):
    """A tested branch that was dropped, got a drop verdict, landed by another route, or whose branch was deleted is no longer waiting."""
    dropped, jobs = ready.dropped_branches(root), ready._job_states(root)
    for branch, v in st["branches"].items():
        repo = v.get("repo")
        if only_branch and branch != only_branch: continue
        if only_repo and repo and os.path.realpath(repo) != os.path.realpath(only_repo): continue
        if v.get("state") != "tested": continue
        if jobs.get(v.get("job_tid") or v.get("tid") or restack.tid(branch)) == "dropped": _SET(st, branch, state="dropped", note="job closed by swarm drop"); continue
        if branch in dropped or v.get("candidate") in dropped: _SET(st, branch, state="dropped", note="branch closed by swarm drop"); continue
        vs = _tested_verdicts(root, branch, v)
        if "drop" in vs and "land" not in vs: _SET(st, branch, state="parked", note="review verdict drop"); continue
        if not repo: _SET(st, branch, state=""); continue
        if not pathlib.Path(repo).is_dir(): continue
        if not proof.lane_ref(repo, v.get("candidate") or branch) and not proof.lane_ref(repo, branch): _SET(st, branch, state="gone", note="branch deleted"); continue
        ok, how = proof.landed_proof(repo, branch, ready.base_of(repo), status_file=history.status_file(root))
        if ok: _SET(st, branch, state="merged", note=f"already in main ({how})")
