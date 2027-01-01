"""The queue runner: start, watch and finish jobs (format of a brief: README.md). `swarm run` is what swarm.service starts.

The helpers that still live at the top of the repository may not be imported from the package, so the composition
root (the `swarm` script) hands them to wire(). The core modules read them as attributes of this module."""
import fcntl, os, shutil, signal, socket, subprocess, sys, threading, time, urllib.request

from swarm.core import brief as _brief, claim, execute as _execute, flat as _flat, gates, pools, reviews, jobproc as _jobproc, worker as _worker, worktree as _worktree
from swarm.core import brief as brief_reason, prompt as frames, release as deploy, settings
from swarm.core.config import NOOP_RETRY_LINE, load, noop_expected, reexec_uv, retry_brief, retry_lane
from swarm.core.config import save_routing as _save_routing
from swarm.core.privacy import secret_value
from swarm.core.quota import lane_windows, meter_line, meter_stale, recheck_s, reset_window, window_of
from swarm.boxes import group as _box_group, offload as _offload, pins as _pins

_OWNERS = (pools, reviews, gates, claim, _worktree, _pins, _offload, _box_group, _execute, _worker)


def wire(**helpers):
    """Take the helpers, point every owner module at this one, read the config; returns the module. `import run` answers with it."""
    global QUEUE, TAKEN, DONE, OUT, WORK, S, stepped
    this = sys.modules[__name__]
    sys.modules["run"] = this   # a second copy would configure pools again and forget the running jobs
    globals().update(helpers)
    QUEUE, TAKEN, DONE, OUT, WORK = (ROOT / n for n in ("queue", "taken", "done", "out", "work"))
    for m in _OWNERS: m.configure(run_module=this)
    _flat.forward(globals(), *_OWNERS, _jobproc, _brief)
    S = pools.R["schedule"]
    _load_globals()
    stepped = dict.fromkeys(pools.LANES, time.time())
    return this


def save_routing(mut):
    return _save_routing(mut, ROUTING)

def _load_globals():
    """Refresh the tuning and repo values from the live pools.R/S config (import and routing reload share this)."""
    global TOTAL, GO_STOP, STEP, SPACING, SUBQ_MAX, HARD_LIMIT, PROGRESS_WINDOW, POLL, W, PUBLIC, SAFE, SHARED
    global MAX_ATTEMPTS, RATE_ATTEMPTS, GO_MAX_AGE_S, METER_RETRY_S, MEM_RESERVE_KB, HEAVY_BYTES, HAMSTER_MAX
    global DEFAULT_PRIORITY, PROVIDER_RETRY_S, AFTER_GRACE_S, STREAM_QUIET_S, STALL_WORK_S, STALL_REVIEW_S
    T = lambda k: routing.tuning(pools.R, k)
    own = lambda k: settings.get(k, {**pools.R, "schedule": S})
    TOTAL, STEP, SPACING, GO_STOP = S["total"], own("schedule.step_s"), own("schedule.spacing_s"), own("quota.go_stop_percent")
    SUBQ_MAX, HARD_LIMIT, PROGRESS_WINDOW, POLL = (own(f"schedule.{k}") for k in ("subq_max_bytes", "hard_limit_s", "progress_window_s", "poll_s"))
    W, PUBLIC, SAFE, SHARED = pools.R["repos"]["workspace"], pools.R["repos"]["public"], pools.R["repos"]["safe"], tuple(pools.R["repos"]["shared_dirs"])
    MAX_ATTEMPTS, RATE_ATTEMPTS = int(T("max_attempts")), int(T("rate_attempts"))
    GO_MAX_AGE_S, METER_RETRY_S = float(T("go_max_age_s")), float(T("meter_retry_s"))
    MEM_RESERVE_KB, HEAVY_BYTES = int(T("mem_reserve_kb")), int(T("heavy_bytes"))
    HAMSTER_MAX = int(T("hamster_max"))
    DEFAULT_PRIORITY, PROVIDER_RETRY_S = int(T("default_priority")), float(T("provider_retry_s"))
    AFTER_GRACE_S, STREAM_QUIET_S = float(T("after_grace_s")), float(T("stream_quiet_s"))
    STALL_WORK_S, STALL_REVIEW_S = (int(T(k)) for k in ("stall_work_s", "stall_review_s"))
USED_TTL = 10   # pools.used_up() caches one lane's answer this long

start_lock = threading.Lock()

running = []
start_due = {}   # provider (or "host") -> epoch before which it starts no further job


busy = [False]


BUS = ""   # wire() sets it from the installation settings


def reload_routing():
    """Apply edits of the config file (caps, models, time limits, schedule, quota) in place, so no restart kills running jobs."""
    try: new = load(ROUTING, strict=True)
    except SystemExit as e:
        note("-", "-", "routing reload failed, keeping the old one", str(e)[:120]); return
    with pools.lock:
        old = pools.R["lanes"]
        gone = {k: {**v, "cap": 0} for k, v in old.items() if k not in new["lanes"]}   # a removed lane keeps its settings for running jobs and takes no more
        S.update(new["schedule"])   # in place, other threads hold it
        for k in S.keys() - new["schedule"].keys(): del S[k]   # a removed key falls back to its default
        pools.R.update(new, schedule=S, lanes={**gone, **new["lanes"]})
        if "tuning" not in new: pools.R.pop("tuning", None)   # a removed tuning block falls back instead of keeping stale values
        _load_globals()
        for k, l in pools.R["lanes"].items():
            fresh = pools.lane_row(l)
            if k not in pools.LANES or pools.LANES[k][3] != l["cap"]:
                pools.cap[k] = l["cap"]
            pools.LANES[k] = fresh
            pools.active.setdefault(k, 0); stepped.setdefault(k, time.time())
    note("-", "-", "routing reloaded", " ".join(f"{k}={v[3]}" for k, v in pools.LANES.items() if v[3]))


def worker_guard(lane):
    """worker() marked: a thread that dies on an exception is replaced by serve(), never counted as capacity (B8)."""
    try:
        worker(lane)
    except BaseException as e:
        threading.current_thread().crashed = True
        import traceback
        tb = "".join(traceback.format_exception(type(e), e, e.__traceback__))
        row = " ".join(pools.scrub(f"{type(e).__name__}: {e}\n{tb}").split())[-4000:]
        note("-", lane, "worker died", row)


def watchdog_ping():
    """sd_notify WATCHDOG=1 on $NOTIFY_SOCKET (systemd WatchdogSec liveness); a no-op without it."""
    sock = os.environ.get("NOTIFY_SOCKET")
    if not sock: return
    if sock.startswith("@"): sock = "\0" + sock[1:]
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); s.connect(sock); s.sendall(b"WATCHDOG=1\n"); s.close()
    except OSError: pass


def serve():
    """One thread per cap slot; watch the config file and add threads when a cap grows; a crashed worker is replaced at once. Returns when every worker has stopped (STOP file)."""
    threads, seen, next_reviews = {}, ROUTING.stat().st_mtime, 0.0
    while True:
        watchdog_ping()
        deploy.sync_hold()
        nowt = time.time()
        if nowt >= next_reviews:
            try:
                queue_tested_reviews()
                next_reviews = nowt + 15
            except Exception as e:
                next_reviews = nowt + 60
                note("-", "-", "review gate failed", f"{type(e).__name__}: {e}"[:120])
        if not (ROOT / "STOP").exists():
            for lane, v in list(pools.LANES.items()):
                have = threads.setdefault(lane, [])
                have[:] = [th for th in have if th.is_alive() or not getattr(th, "crashed", False)]   # dead crashed workers leave their slot so a replacement starts
                while len(have) < (max(v[3], pools.R.get("bounds", {}).get(lane, [0, 0])[1]) if pooled(lane) or v[3] else 0):   # threads up to the bounds' top: slot_cap() may lend a lane that many
                    have.append(threading.Thread(target=worker_guard, args=(lane,))); have[-1].start()
        ended = [th for have in threads.values() for th in have]
        if not any(th.is_alive() for th in ended) and ((ROOT / "STOP").exists() or ended and not any(getattr(th, "crashed", False) for th in ended)):   # all caps 0: keep watching the config file; a crashed worker is replaced next round
            return
        dump_skip_counts()
        dump_idle_lanes()
        try: record_slot_refusal()
        except Exception as exc: print(f"slot refusal log: {type(exc).__name__}", file=sys.stderr)
        time.sleep(10)
        try: now = ROUTING.stat().st_mtime
        except OSError: continue
        if now != seen:
            seen = now; reload_routing()


def _take_runner_lock():
    """One runner per queue. The kernel frees the lock when this process ends, and Python opens files close-on-exec, so no job keeps it."""
    ROOT.mkdir(parents=True, exist_ok=True)   # a first start on a new state folder
    from swarm.core.landing import state as landing_state
    try:
        lock = landing_state.hold_lock(ROOT / "runner.lock", wait=False)
    except BlockingIOError:
        raise SystemExit("swarm run: a runner is already active")
    return lock


def main():
    global _LOCK
    only_installed("swarm run")
    _LOCK = _take_runner_lock()   # held for the life of the process
    signal.signal(signal.SIGTERM, on_term)   # before any startup work: a stop at any point saves WIP like a restart
    signal.signal(signal.SIGINT, on_term)
    threading.Thread(target=_execute.stop_watch, daemon=True).start()
    for d in (QUEUE, TAKEN, DONE, OUT, WORK): d.mkdir(parents=True, exist_ok=True)   # the runner may start before any add, on a new state folder
    deploy.mark_running()
    deploy.mark_started(); deploy.sync_hold()
    sandbox.cleanup_snaps()
    sandbox_a37._load(_offload.attach_boxes("agent37"))   # adopt boxes a previous process left; those with a recorded job stay with it
    sandbox_a37.QUEUE_WORK = lambda: any(QUEUE.glob("*.md"))
    A37_SLOTS._show()   # clear the count a previous process left
    load_tried()
    pools.load_pauses()
    _sync_provider_retries()
    recover_taken()
    _offload.reattach_boxes()
    job_slice()
    threading.Thread(target=a37_sweeper, daemon=True).start()
    serve()
