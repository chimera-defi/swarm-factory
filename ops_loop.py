#!/usr/bin/env python3
"""ops_loop: hourly maintenance duties with receipts in OPS_LOOP.log; --dry changes nothing."""
import collections, contextlib, datetime, fcntl, hashlib, importlib.machinery, importlib.util, json, os, pathlib, re, shutil, sqlite3, subprocess, sys, tempfile, time
import swarm_paths

from swarm_paths import CODE, CRSS, ROOT, only_installed, tool
from swarm.core.paths import json_load, json_save
sys.path.insert(0, str(CODE))
import routing, land_ready, merge_train, run as swarm_run
from swarm.core import brief as brief_reason, campaign
from swarm.adapters import probe as qp
from swarm.core.landing import restack as rebase, proof as lp
from swarm.core import flat as _flat
from swarm.core import allocator as _alloc
from swarm.core import clean as _clean
from swarm.core import queue as _queue
from swarm.core import scheduler as _scheduler
from swarm.core import state as _state
from swarm.addons import operator as _operator
from swarm.core import history as sr
from swarm.addons import pulse, reports, scorecard
from swarm.addons import feedback as fb
from swarm.core import notify as recipient
from swarm.core import telemetry
from swarm.core import claim as _claim, dropped as drops_audit, groom as _groom, history as _history, requeue as _requeue
from swarm.core.landing import state as _lstate
from swarm.core import release as deploy
HOME = pathlib.Path.home()
LEDGER, WS = HOME / ".sessions/launcher-ledger", HOME / "workspace"
DRAFTS = HOME / ".sessions/swarm-rsi/drafts"   # outside git, so a drafting job writes in place
QUALITY = "No new docs, no review briefs, at most one test, small and clean; verify the real thing end to end.\n"
WAITS = re.compile(r"rate limit|quota|paused \d+ min", re.I)
DRY = "--dry" in sys.argv

def paused():
    return (ROOT / "NO_NUDGE").exists()

def module(name, path):
    ld = importlib.machinery.SourceFileLoader(name, str(path))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld)); ld.exec_module(m)
    return m

sw = module("swarm_cli_file", tool("swarm", ROOT))

def run(*a, cwd=None, timeout=300, env=None):
    routing.git_clear_if_write(a)
    try: r = subprocess.run(a, capture_output=True, text=True, cwd=cwd, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.TimeoutExpired) as e: return 124, str(e)
    return r.returncode, (r.stdout + r.stderr).strip()

def git(d, *a):
    rc, out = routing.git_cached("op", d, a, lambda: run("git", "-C", str(d), *a))
    return out if rc == 0 else ""

def read(p, default=""):
    try: return routing.read_cached(p, default)
    except OSError: return default   # missing, or moved by a running job between the glob and the read

def jload(p, default):
    """JSON from a missing or half-written state file: default when absent, invalid or null."""
    v = json_load(p, default)
    return default if v is None else v

def put(name, text):
    """Whole or not at all: the tick, the tuner and the train read each other's files while they run."""
    if DRY: return
    tmp = ROOT / f".{name}.{os.getpid()}.tmp"
    tmp.write_text(text); os.replace(tmp, ROOT / name)

def post(st, to, text, key=None, limit=900):
    """One bus row per distinct message; True when posted or already posted."""
    key = key or "ops-loop-" + hashlib.sha1((to + text).encode()).hexdigest()[:16]
    if key in st.setdefault("posted", []): return True
    if DRY: return False
    if recipient.notice_blocked(["python3", "bin/coordination_bus_cli.py"]): return False
    rc, out = run("python3", "bin/coordination_bus_cli.py", "post", "--idempotency-key", key, "--sender", "swarm-ops-loop",
                  "--recipient", to, "--kind", "report", "--summary", text[:limit], cwd=HOME / "agent-host-chat-control", timeout=5)
    # IDEMPOTENCY_CONFLICT: the key already posted, with other text, so a retry can never pass
    if rc == 0 or "IDEMPOTENCY_CONFLICT" in out: st["posted"] = (st["posted"] + [key])[-500:]; return True
    return False

def swarm(*a):
    return (0, "dry") if DRY else run(str(tool("swarm", ROOT)), *a)

def log_line(duty, text):
    line = f"{time.strftime('%m-%d %H:%MZ', time.gmtime())}\t{duty}\t{text}"
    print(line)
    if not DRY:
        with open(ROOT / "OPS_LOOP.log", "a") as f: f.write(line + "\n")

def flag(st, text, key=None):
    """Add text to OPS_EXCEPTIONS.md; key dedupes a daily post through inv_once."""
    if key is not None:
        once = st.setdefault("inv_once", {})
        if key in once: return   # already flagged today: one post per day
        once[key] = time.strftime("%Y-%m-%d", time.gmtime())
        while len(once) > 64: once.pop(next(iter(once)))
    st.setdefault("exceptions", []).append(text)

class _Hooks:
    """Path and side-effect helpers handed to core owner functions as env."""
    ops_module_name = __name__
    digest_sources = "the telemetry store and routing config"
    @property
    def root(self): return ROOT
    def status_file(self, root): return sr.status_file(root)
    def landed_file(self, root): return lp.landed_file(root)
    def land_ready_file(self, root): return pathlib.Path(root) / "LAND_READY.tsv"
    def telemetry_file(self, root): return pathlib.Path(root) / ("telemetry" + ".db")
    @property
    def done_push(self):
        return recipient
    @property
    def land_share(self):
        import land_share
        return land_share
    @property
    def archive(self):
        from swarm.core.landing import archive
        return archive
    @property
    def queue_groom(self): return _groom
    def load_routing(self): return sw.load()
    def landed_proof(self, repo, branch, base, status_file=None): return lp.landed_proof(repo, branch, base, status_file=status_file)
    def log_no_landed(self, root, branch, how): lp.log_no_landed(root, branch, how)
    def landed_lock(self, root): return lp.landed_lock(root)
    def archived_landed(self, root): return lp.archived_landed(root)
    def status_stamp(self): return sr.ts_stamp()
    def credit_lands(self, branches):
        tm = tele(); con = tm.connect()
        try: tm.credit_lands(con, briefs={tm._base(tm.lp._tid(x) or x) for x in branches}); con.commit()
        finally: con.close()
    def archive_hook(self, root):
        import archive_land
        return archive_land.hook(root)
    def tidy_repos(self, R=None, extra=()): return tidy_repos(R, extra)
    def tidy_routing(self): return tidy_routing()
    def _tidy_run(self, st, dry=None, conf=None, now=None): return _tidy_run(st, dry, conf, now)

_ENV = _Hooks()

# The drop audit and the queue groom take the old modules they may not import from here.
def _fill():   # fill.py loads the config at import time, so it must stay lazy
    import fill
    return fill

def _groom_swarm(root):
    mod = sys.modules.get("groom_swarm_file") or module("groom_swarm_file", tool("swarm", swarm_paths.ROOT))
    sys.modules["groom_swarm_file"] = mod
    mod.ROOT = pathlib.Path(root)
    return mod

def _groom_reap(root, cwd, branches):
    if repo := tidy_repo_of(cwd): tidy_reap(repo, branches, root=root)

_requeue._HOOKS.update(ROOT=swarm_paths.ROOT, tool=swarm_paths.tool, history=_history, brief_reason=brief_reason, campaign=campaign,
                       routing=routing, sr=sr, lp=lp, rebase=rebase, dr=_history, lstate=_lstate, claim=_claim,
                       fill=_fill)
_requeue.ROOT, _requeue.routing, _requeue.lp, _requeue.rebase = swarm_paths.ROOT, routing, lp, rebase
_groom._HOOKS.update(swarm=_groom_swarm, run=lambda root: swarm_run, fill=_fill, telemetry=telemetry, reap=_groom_reap)

def tele():
    """The one telemetry module, pointed at the (test-movable) ROOT."""
    from swarm.core import telemetry
    if telemetry.ROOT != ROOT: telemetry.ROOT = ROOT
    return telemetry

def runway_flags(st, text):
    """Prepaid balances under 3 days at 7-day burn go to the exceptions list."""
    for w in _operator.runway_warnings(text, datetime.datetime.now(datetime.timezone.utc)):
        flag(st, "runway " + w)

_flat.forward(globals(), _state, _alloc, _clean, _scheduler, _queue, _operator, fb, ctx=_ENV)

_guard = guard_duty
def guard_duty(st, duty, day=None):
    """The shared guard, timed: all three passes (tick, train, tune) run their steps through here."""
    wall, cpu = time.monotonic(), sum(os.times()[:4])
    try: return _guard(st, duty, day)
    finally:
        if not DRY: tele().log_step(duty.__name__, time.monotonic() - wall, sum(os.times()[:4]) - cpu)

_queued = []
OWNER = recipient.OWNER
_OWNER_ORIG = OWNER

# ---- 4b merge train: rebase READY branches, test, merge auto repos --no-ff (one repo at a time, max 3 branches/repo)
def train(st):
    return merge_train.run_tick(root=ROOT, dry=DRY)

# ---- 4c restack: rebase LAND_READY or live-brief lane branches onto the latest default tip; conflicts cached per (branch tip, main sha)
def restack(st):
    return rebase.tick(root=ROOT, dry=DRY)

def keep_recent(st, more=()):
    """Keep exceptions for 65 min, so the hourly gate sees what one run noticed."""
    now = time.time()
    st["recent"] = {k: t for k, t in st.get("recent", {}).items() if now - t < 3900} | {x: now for x in [*st["exceptions"], *more]}

def _gr(repo, *a, timeout=60):
    """One git call for grooming: never prompt for credentials."""
    return run("git", "-C", str(repo), *a, timeout=timeout, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})

def gq(d, *a):
    """One read-only git call (no index refresh, no optional locks); stdout, or None on failure."""
    r = subprocess.run(["git", "--no-optional-locks", "-C", str(d), *a], capture_output=True, text=True, errors="surrogateescape", stdin=subprocess.DEVNULL)
    return r.stdout if r.returncode == 0 else None
def du(p):
    """Disk bytes under p; du does not follow symlinks."""
    out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True).stdout.split()
    return int(out[0]) * 1024 if out else 0
def pin(repo, name, tips):
    """Keep each tip as refs/swarm-pruned/<id>/<n> (never overwrites); False if any step fails."""
    n0 = len((gq(repo, "for-each-ref", "--format=%(refname)", f"refs/swarm-pruned/{name}/") or "").split())
    return all(run("git", "-C", repo, "update-ref", f"refs/swarm-pruned/{name}/{n0 + i}", sha)[0] == 0 for i, sha in enumerate(tips))
def niced(*cmd):   # ionice only where present (same guard as run.py), nice always
    return run(*(["ionice", "-c3"] if shutil.which("ionice") else []), "nice", "-n", "19", *cmd)
def rmtree(p):   # regenerable-dir removal, niced so it never competes with the ops loop for io
    return niced("rm", "-rf", str(p))[0]

def jsave(p, data):
    json_save(p, data)

def config_check(st):
    """Report when routing.load fell back to its newest good backup."""
    try: routing.load(strict=True)
    except SystemExit as e: flag(st, f"{e}; the swarm runs on the newest good backup")

def main():
    with open(ROOT / ".ops_loop.lock", "w") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError: return print("ops_loop already running")
        st = jload(ROOT / "ops_state.json", {})
        if (ROOT / "tune_state.json").exists(): st = {k: v for k, v in st.items() if k not in TUNE_KEYS}   # they live there now
        st["exceptions"] = []
        day = time.strftime("%F", time.gmtime())
        for duty in (paid_guard, credit_todo_clear, config_check, health, requeue, pinned_watchdog, sweep_states, standing_fill, backfill, surge, supply, reconcile, groom, groom_unreviewed, landing, review_fixes, landed_notify, push, status_now, verify, deps_merge, upgrades, self_improve, feedback, due, tidy, telemetry_tick, quota_probe_tick, brief_bounces, insights, drops_duty, drops_neverland, sweep_line, watch, pulse_snapshot, digest, failures_digest):
            line = guard_duty(st, duty, day)
            already_logged = st.pop("_tidy_logged", False) if duty is tidy else False
            if line and not already_logged: log_line(duty.__name__, line)
            put("ops_state.json", json.dumps(st))
        st["recent"] = st.get("recent", {}) | jload(ROOT / "train_state.json", {}).get("recent", {})
        keep_recent(st, jload(ROOT / "tune_state.json", {}).get("exceptions", []))
        put("OPS_EXCEPTIONS.md", "".join(f"- {x}\n" for x in st["recent"])); put("ops_state.json", json.dumps(st))

def cli(argv):
    """Pick the pass from argv; unknown arguments stop before acting."""
    import argparse
    ap = argparse.ArgumentParser(prog="ops_loop.py", allow_abbrev=False, description="Swarm maintenance. With no argument: one full pass, for real.")
    which = ap.add_mutually_exclusive_group()
    which.add_argument("--train", action="store_true", help="landing pass only")
    which.add_argument("--tune", action="store_true", help="lane cap pass only")
    ap.add_argument("--dry", action="store_true", help="print what a pass would do, change nothing")
    a = ap.parse_args(argv)
    return tune if a.tune else land if a.train else main

if __name__ == "__main__":
    from routing import reexec_uv
    duty = cli(sys.argv[1:])
    if not DRY: only_installed("ops_loop.py")
    reexec_uv(__file__)
    duty()
