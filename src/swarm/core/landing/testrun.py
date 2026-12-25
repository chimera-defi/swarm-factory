"""Merge-train test running: pick a command for a branch, run it on the host or in an Agent37 box, batch ready branches into one stack, and keep the tested rows in train.json current. merge_train.py injects the names this one may not import and forwards every moved name back."""
import base64, os, pathlib, re, shlex, shutil, subprocess, threading, time

from swarm.boxes import agent37, job
from swarm.core import history
from swarm.core.landing import proof, ready, resolve as _resolve, restack, state as landing_state
from swarm.core.landing.resolve import _git, _run   # the train's git helpers, one copy in the package
from swarm.core.paths import ROOT

# Injected by merge_train.py; each default keeps this module importable and testable on its own.
_ROUTING_LOAD = lambda: {}                                            # routing.load
_ROUTING_PATH = None                                                  # routing.PATH
_A37 = agent37                                                        # the flat sandbox_a37 module (a box job's backend)
_WORKTREE = lambda *a, **k: None                                      # merge_train._worktree
_LANDED_SKIP = lambda *a, **k: False                                  # merge_train._landed_skip
_STALE_BASE = lambda *a, **k: None                                    # merge_train._stale_base
_SET = lambda st, branch, **kw: st.setdefault("branches", {}).setdefault(branch, {}).update(kw)   # merge_train._set
_BASE_TID = lambda tid: tid or ""                                     # merge_train._base_tid

SANDBOX_TEST_LIMIT = 1200   # seconds a box test may go without progress (a slow upload/boot/test keeps beating): then free the box, not tested

def _train_has_lane_commits(repo, main, train, candidate, fork):
    base = fork or _git(repo, "merge-base", main, candidate) or main
    lane = set(_git(repo, "log", "--no-merges", "--format=%s", f"{base}..{candidate}").splitlines())
    return bool(lane and (train_c := set(_git(repo, "log", "--no-merges", "--format=%s", f"{main}..{train}").splitlines())) and lane & train_c)

def _uv_pytest(wt):
    """pytest under uv, the cwd on sys.path; --frozen needs a lockfile, --isolated resolves without writing one."""
    unlocked = (pathlib.Path(wt) / "pyproject.toml").is_file() and not (pathlib.Path(wt) / "uv.lock").is_file()
    return f"uv run {'--isolated' if unlocked else '--frozen'} --with pytest python -m pytest"

def _tests_for(repo, wt, main, train, tests, name):
    if not isinstance(tests, dict): tests = {}   # a bare path/command (or any non-map) is not a repo -> test command table
    for k in (name, str(repo), os.path.realpath(str(repo))):
        v = tests.get(k)
        if isinstance(v, str) and v.strip(): return v
    changed = [f for f in _git(wt, "diff", "--name-only", f"{main}..{train}").splitlines() if f]
    picks = []
    for f in changed:
        p = pathlib.Path(f); b = p.name
        if b.endswith(".py") and (b.startswith("test_") or b.endswith("_test.py")): picks.append(f)
        elif b.endswith(".py"):
            stem = p.stem
            for base in (p.parent, pathlib.Path("."), pathlib.Path("tests"), pathlib.Path("tests/unit")):
                for tp in (base / f"test_{stem}.py", base / f"{stem}_test.py"):
                    if (wt / tp).is_file(): picks.append(str(tp))
    picks = list(dict.fromkeys(p for p in picks if (wt / p).is_file()))
    if picks:
        return (_uv_pytest(wt) if shutil.which("uv") else "python3 -m pytest") + " -q " + " ".join(shlex.quote(p) for p in picks)
    cmds = []
    for f in changed:
        if not (wt / f).is_file(): continue
        q = shlex.quote(f)
        if f.endswith(".py"): cmds.append(f"python3 -m py_compile {q}")
        elif f.endswith(".sh"): cmds.append(f"bash -n {q}")
        elif f.endswith((".js", ".mjs", ".cjs")): cmds.append(f"node --check {q}")
    cmds.append(f"git diff --check {shlex.quote(main)}..{shlex.quote(train)}")
    return " && ".join(cmds)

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
    try:
        if "agent37" not in ((_ROUTING_LOAD().get("sandbox") or {}).get("provider") or []): return False
        return bool(_A37.available())
    except Exception:
        return False

def _run_tests_sandbox(cmd, wt):
    did = prepared = None
    try:
        branches = ()
        if re.search(r"\bgit\b", cmd):
            branches = tuple(dict.fromkeys(
                [b for b in ("main", "master") if subprocess.run(["git", "-C", str(wt), "show-ref", "--verify", "--quiet", f"refs/heads/{b}"], capture_output=True).returncode == 0]
                + [b for b in [subprocess.run(["git", "-C", str(wt), "symbolic-ref", "-q", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()] if b]))
        prepared = job.prepare(str(wt), _A37, branches=branches, history=bool(branches), load_stop=_ROUTING_LOAD()["schedule"].get("load_stop", os.cpu_count()), other_running=lambda: any((ROOT / "live").glob("*.start")))
        did = _A37.create("merge-train")
        # a box's system python3 has no pytest and sees none of the synced .venv; uv is on every box and sees both
        cmd = re.sub(r"^python3 -m pytest\b", _uv_pytest(wt), cmd)
        box_cmd, rp = cmd, pathlib.Path(_ROUTING_PATH) if _ROUTING_PATH else None
        try:
            if rp and rp.is_file():
                b64, dest = base64.b64encode(rp.read_bytes()).decode(), f"~/.config/crss/{rp.name}"
                box_cmd = f"mkdir -p ~/.config/crss && printf %s {shlex.quote(b64)} | base64 -d > {dest} && export SWARM_ROUTING={dest}; {cmd}"
        except OSError: pass
        orig_direct, res = _A37.DIRECT, {}
        def _job():
            try: res["ok"] = job.run_job(did, "train", str(wt), box_cmd, "", 900, backend=_A37, branches=branches, include_setup=False, history=bool(branches), collect_patch=False, snapshot=prepared)
            except BaseException as e: res["err"] = e
        try:
            _A37.DIRECT = min(orig_direct, 200_000)
            active = getattr(_A37, "ACTIVE", None)
            if active is not None: active[did] = time.time()
            t = threading.Thread(target=_job, daemon=True); t.start(); started = time.time()
            while t.is_alive():
                t.join(min(0.05, max(0.005, SANDBOX_TEST_LIMIT / 10)))
                if not t.is_alive(): break
                last = active.get(did, started) if active is not None else started
                if time.time() - max(started, last) >= SANDBOX_TEST_LIMIT:
                    try: _A37.delete(did)
                    except Exception: pass
                    return None, f"box test no progress for {SANDBOX_TEST_LIMIT} s (not tested)"
            if "err" in res: raise res["err"]
            rc, text, _, _ = res["ok"]
        finally:
            _A37.DIRECT = orig_direct
    except Exception:
        if prepared: prepared["snap"].cleanup()
        if did:
            try: _A37.delete(did)
            except Exception: pass
        raise
    try: _A37.release(did)
    except Exception:
        try: _A37.delete(did)
        except Exception: pass
    lines = text.strip().splitlines()
    gap = next((x for x in lines if "No module named" in x), None) if rc else None   # pytest ends on a count: the missing module is further up
    return rc == 0, ((gap or lines[-1])[-200:] if lines else f"rc={rc}")

def _run_tests_host(cmd, wt):
    try: r = subprocess.run(cmd, shell=True, cwd=str(wt), capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired: return False, "timeout 900 s"
    lines = (r.stdout + r.stderr).strip().splitlines()
    return r.returncode == 0, (lines[-1][-200:] if lines else f"rc={r.returncode}")

def _sandbox_drain():
    try:
        if _A37.POOL: _A37._pool_drain()
    except Exception: pass

def _box_gap(note):
    """A failure that says the box lacks a module, tool or git ref; the host's word (marked) is final."""
    return bool(re.search(r"No module named|No such file or directory|command not found|git <command>|unknown revision|bad revision|Unable to find lockfile", note)) and "(host)" not in note

def _run_tests(cmd, wt):
    box = ""   # a real box failure is kept beside the host's verdict
    if _sandbox_enabled() and proof.repo_key(wt) != proof.repo_key(ROOT):   # the swarm's own suite takes 3 min here and never ends in a box (15 min limit)
        try:
            ok, tail = _run_tests_sandbox(cmd, wt)
            if ok is None: return None, tail
            if ok: return ok, tail   # a box failure is confirmed here: boxes fail tests the host passes
            if not _box_gap(tail): box = f"; box: {tail}"
        except Exception: pass
    ok, tail = _run_tests_host(cmd, wt)
    return ok, tail if ok else f"{tail} (host){box}"   # the host's word first: callers read how it starts

def _batch_green(root, repo, wt, main, st, ready, limit, tests, name, deadline):
    """Merge READY branches into one stack and test it once; a red stack is halved to its longest green start.
    Returns (branches in stack order, their tree hashes); a branch outside it, or whose tree differs later, gets its own test."""
    stack, base = [], _git(repo, "rev-parse", main)
    if limit < 2 or len(ready) < 2 or _WORKTREE(repo, wt, main): return [], set()
    size = st.setdefault("stack_max", {})   # repo -> stack size: halved when a stack's test gave no answer (timeout), doubled when it passed whole
    limit = min(limit, size.get(name, limit))
    for branch, job_tid, _, _ in ready[:limit]:
        v = st["branches"].get(branch, {})
        ref = v["candidate"] if v.get("candidate") and _git(repo, "rev-parse", "--verify", "-q", v["candidate"]) else branch
        if v.get("state") not in (None, "", "tested", "main-moved") or _run(repo, "merge-base", "--is-ancestor", ref, main)[0] == 0 \
                or _LANDED_SKIP(root, repo, main, branch, job_tid) or _resolve._review_branches(repo, root, job_tid) or _STALE_BASE(repo, main, ref): continue
        prev = _git(wt, "rev-parse", "HEAD")
        if _run(wt, "merge", "--no-ff", "-q", "-m", f"stack {branch}", ref)[0]:
            _run(wt, "merge", "--abort"); continue
        head = _git(wt, "rev-parse", "HEAD")
        stack.append((branch, head, _tests_for(repo, wt, prev, head, tests, name)))   # each step's own command: one without tests keeps its syntax check
    def test(n):
        if _run(wt, "checkout", "-q", "--detach", stack[n - 1][1])[0] or _git(wt, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"): return None
        ok, tail = _run_tests(" && ".join(dict.fromkeys(c for _, _, c in stack[:n])), wt)
        return None if ok is None or not ok and tail.startswith("timeout") else ok
    good, bad, n = 0, len(stack) + 1, len(stack)
    while len(stack) > 1 and bad - good > 1 and (n == len(stack) or time.monotonic() < deadline):
        ok = test(n)
        if ok is None or ok and n == len(stack): size[name] = max(2, len(stack) * 2 if ok else len(stack) // 2)
        if ok is None: break
        good, bad = (n, bad) if ok else (good, n); n = (good + bad) // 2
    _run(wt, "checkout", "-q", "--detach", base)
    return [b for b, _, _ in stack[:good]], {_git(repo, "rev-parse", f"{h}^{{tree}}") for _, h, _ in stack[:good]}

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
