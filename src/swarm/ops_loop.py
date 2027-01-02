"""ops_loop: hourly maintenance duties with receipts in OPS_LOOP.log; --dry changes nothing."""
import logging
import collections, functools, contextlib, datetime, fcntl, hashlib, importlib, importlib.machinery, importlib.util, inspect, json, os, pathlib, re, shutil, sqlite3, subprocess, sys, tempfile, time
from swarm import app, cli as sw
from swarm.app import routing
from swarm.core import paths
from swarm.core.paths import CODE, ROOT, json_load, json_save, tool
from swarm.core import brief as brief_reason, campaign
from swarm.adapters import probe as qp
from swarm.core.landing import restack as rebase, proof as lp
from swarm.core import allocator as _alloc
from swarm.core import clean as _clean
from swarm.core import queue as _queue, supply as _supply
from swarm.core import refill as _refill, requeue as _requeue
from swarm.core import scheduler as _scheduler
from swarm.core import state as _state
from swarm.addons import lazy
from swarm.core import history as sr, settings
from swarm.core.state import (
    CHAIN, _DB, _LANDED_TXT, _LIVE, UNREVIEWED_PER_RUN, UNREVIEWED_CHAIN, NOT_CODE, LANDING_INTERVAL_S,
    RESTART_DEFERRALS, ARCHIVE_MAX, NOTIFY_GAP_S, BRIEF_FIX, health, land_table, land_rate_line, invariants,
    boxload_read, _box_alarm, boxload_line, boxload_alarm, quota_probe_tick, live_ids, telemetry_tick, sync_docs,
    land, training, groom_conf, groom, groom_file, _wt_gitdir, _groom_repos, _wt_branch, _reconcile_queued,
    _groom_mains, groom_unreviewed, _groom_unreviewed, landing, no_change_streaks, deploy_companion,
    landing_batch_hold, drift_skip, drift_swarm, verify, newest, _gather_base, gather, gather_live, reflog_tips,
    pin_tidy, pin_dirty, archive_ignored, _landed_info, landed_notify, push, status_now, notify_once,
    _missing_sessions, watch_causes, watch, heartbeat, brief_bounces,
)
from swarm.core.allocator import (
    SRC, SPIKE_N, SPIKE_S, SPIKE, CAP_STEP, CAP_MAX, CAP_FLOOR, Lane, _now, _iso, _as_int, _lanes_dict, _off, _payg,
    _ahead, _info, _elig_map, _has_elig, _no_elig, _better, allocate, ASK_S, MIN_JOBS, _waits, _moves_line, _quota,
    _onset, doctor, ask_held, cap_rate, rate_cut, slowed, pool_used, pool_held, queue_wait_min, cap_total,
    PROVIDER_PARK_N, PROVIDER_PARK_S, provider_park, quota_ahead, spiking, cap_mult_up, cap_mult_down, cap_from_mult,
    _cap_entry, _iso_ts, cap_events, lane_facts, conf, _off_now, rebalance, save_caps, TUNE_KEYS, lift_holds,
    _below_floor, tune, set_caps,
)
from swarm.core.clean import (
    MARK, REGEN, GIB, STEP_LOG_S, _step_log, SWEEP_EVERY, TIDY_PRESSURE_MIN, TMP, OWN_TMP_GLOBS, _MKDTEMP, _tmp_kind,
    PROVEN, PROVEN_BASE, ARCHIVE_DIRS, tidy_conf, _zstd, _archive_names, _pack_out_archive, _inside, tidy_roots,
    tidy_safe, _brief_archive, tidy_briefs, tidy_statuses, tidy_base, tidy_merged, PROOF_NEG, PROOF_NEG_KEEP, FACTS,
    FACTS_KEEP, _FACTS, _FACTS_DIRTY, _facts, _fact_note, _facts_flush, _NEG, _NEG_DIRTY, _proof_neg,
    _proof_neg_flush, _branch_tip, _landed_proof, _tidy_candidates, _tidy_statuses, _tidy_proof, tidy_picked,
    _picked_fact_key, tidy_changes, _git_fast, _head_file, _pass_ref_sha, tidy_wt, tidy_scan_wt, AGENT_ARGV0,
    IGNORE_ARGV0, tidy_busy, tidy_routing, tidy_repos, tidy_reconcile, tidy_leftover_dir, tidy_committed,
    _tidy_pressure, _systemd_unit_paths, _unit_protects, _TidyRun, _TidyContext, _tidy_worktrees_under,
    _tidy_discover_repos, _wt_ct, _tidy_dirty_worktree, _tidy_worktree_why, _tidy_sweep_worktrees,
    _tidy_sweep_deferred, _tidy_sweep_other_worktrees, _tidy_prune_repos, _tidy_known_paths, _tidy_scratch_index,
    _tidy_sweep_scratch, _tidy_pack_out, _tidy_expire_archives, _tidy_sweep_out, _tidy_archive_dirs,
    _tidy_clean_leftovers, _tmp_sweep, _tidy_sweep_tmp, _tidy_finish, _tidy_run, tidy, tidy_repo_of, _queued_briefs,
    tidy_reap, _reap_scratch,
)
from swarm.core.scheduler import (
    SWEEP_INTERVAL_S, SWEEP_WORK_CACHE_S, INSIGHTS, QUEUE_LOW_N, QUEUE_LOW_S, _num, sweep_queue_counts,
    sweep_restart, sweep_offload_count, sweep_merges_per_hour, sweep_paid, sweep_work_bytes, sweep_work_fmt,
    sweep_queue_briefs, sweep_public, sweep_lane_match, sweep_idle_lane, sweep_finished_unmerged, sweep_flag,
    north_star, sweep_line, queue_low_wake, insight_since, insight, rv_findings, lane_findings, wait_findings,
    frame_ab, noop_finding, noop_lane_findings, claude_finding, lane_table_rows, insights,
)
from swarm.core.queue import (
    _GATED, RECEIPT, CHECKABLE, LOOP_STEPS_H, LOOP_START, RUNNERS, gated, GATED, asks_file, asks_open_file,
    fleet_tasks_file, asks_table_file, ledger_file_names, base, BOX_GROUP_BLOCK, box_project_key,
    box_groupable_options, _hdr, _stems, _landed_set, _asks_cells, asks_closed, open_rows, repo_of, repo_name,
    runnable_check, bounded, brief_text, row_busy, seen, loop_key, loop_due, loop_outcome, ID_PLACES, id_holder,
    _explicit_repo, review_id_collision, ask_rid_of, add_brief, model_loop, _SAID, _row_status, said_done,
    row_work_exists, queued_count, QUEUE_FLOOR_H, queue_target, lanes_with_room, queue_floor, intake, draft_slot,
    draft, _draft, ask_row_cells, ask_step_blocked, backfill, fillmod, surge_used, _surge_pat, surge_done,
    active_surge, next_surge_id, sweep_key, sweep_parts, sweep_repos, ensure_dirs, sweep_states, _sweep_pending,
    _floor, standing_fill, _why, surge, _surge, covered, _row_age_h, brief_work_exists, _has_successor, _stuck_line,
    _notify_stuck, _allow_nochange_answered_job, _tried_lanes, _lane_left, requeue, STATIC_QUEUE_S, PROPOSE_GAP_S,
    pinned_watchdog, mentions, _brief_cwds, proof, checked, edit_ledger, close_row, fold_duplicates, reconcile,
    _branch_known, _landed_equivalent, drop, cancel,
)
from swarm.core.supply import (
    SUPPLY_SRC, SUPPLY_SKIP, SUPPLY_VENDOR_HEAD, SUPPLY_DAYS, SUPPLY_DRY, SUPPLY_JUDGE_S, SUPPLY_BRANCH_DAYS,
    SUPPLY_RETAKE_DAYS, SUPPLY_FLOOR_RETAKE_S, SUPPLY_GATES, _gate, _gates_line, supply_lanes, vendored, marked,
    marked_many, _landed_passes, _pass_branches, _touched_since, supply_repo, supply,
)
_operator, pulse, reports, fb = lazy("operator"), lazy("pulse"), lazy("reports"), lazy("feedback")
scorecard = lazy("scorecard")
def status_snap(st):
    return pulse.status_snap(st, env=_Env(None, globals(), _ENV))

def _addon_duty(modname, name):
    def duty(*a, **k):
        k.setdefault("env", _ENV)
        return getattr(importlib.import_module(modname), name)(*a, **k)
    duty.__name__ = name
    return duty

def _addon_bound(modname, name):
    fn = getattr(importlib.import_module(modname), name)
    if callable(fn) and inspect.signature(fn).parameters.get("env") is not None:
        def bound(*a, _orig=fn, **k): return _orig(*a, env=_ENV, **k)
        bound.__name__, bound._orig = name, fn
        return bound
    return fn

class _LazyBound:
    """A bound add-on duty imported on first call, so importing ops_loop loads no add-on."""
    def __init__(self, modname, name):
        self._modname, self._name, self.__name__ = modname, name, name
    def __call__(self, *a, **k):
        return _addon_bound(self._modname, self._name)(*a, **k)
    @property
    def _orig(self):
        return getattr(importlib.import_module(self._modname), self._name)

def __getattr__(name):
    if name.startswith("__"): raise AttributeError(name)
    for modname in ("swarm.addons.operator", "swarm.addons.feedback"):
        if name in vars(importlib.import_module(modname)): return _addon_bound(modname, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def __dir__():
    names = set(globals())
    for modname in ("swarm.addons.operator", "swarm.addons.feedback"):
        names |= set(vars(importlib.import_module(modname)))
    return sorted(names)
from swarm.core import notify as recipient
from swarm.core import telemetry
from swarm.core import claim as _claim, dropped as drops_audit, groom as _groom, history as _history, requeue as _requeue
from swarm.core.landing import ready as land_ready, state as _lstate, train as merge_train   # noqa: F401  (duties read land_ready through env)
from swarm.core import release as deploy
swarm_run = app.runner()
CRSS = sw.CRSS
HOME = pathlib.Path.home()
LEDGER = pathlib.Path(os.environ.get("SWARM_LEDGER") or routing.site("ledger") or ROOT / "ledger").expanduser()   # without one the ledger duties find nothing
try: _WS = (routing.load().get("repos") or {}).get("workspace") or ""
except (Exception, SystemExit): _WS = ""
WS = pathlib.Path(os.environ.get("SWARM_WORKSPACE") or _WS or HOME / "workspace").expanduser()
DRAFTS = pathlib.Path(os.environ.get("SWARM_DRAFTS") or routing.site("drafts") or ROOT / "drafts").expanduser()  # not tracked, so a drafting job writes in place
QUALITY = settings.get("ops.brief_tail").rstrip() + "\n"
WAITS = re.compile(r"rate limit|quota|paused \d+ min", re.I)
DRY = "--dry" in sys.argv

def paused():
    return (ROOT / "NO_NUDGE").exists()

def module(name, path):
    ld = importlib.machinery.SourceFileLoader(name, str(path))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld)); ld.exec_module(m)
    return m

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
    to = recipient.bus_recipient(recipient._config.successor(to))
    key = key or "ops-loop-" + hashlib.sha1((to + text).encode()).hexdigest()[:16]
    if key in st.setdefault("posted", []): return True
    if DRY: return False
    bus = recipient.BUS
    if not bus: return False
    if recipient.notice_blocked([sys.executable, str(bus)]): return False
    rc, out = run(sys.executable, str(bus), "post", "--idempotency-key", key, "--sender", "swarm-ops-loop",
                  "--recipient", to, "--kind", "report", "--summary", text[:limit], *recipient.meta_evidence_args("swarm-ops-loop"),
                  cwd=pathlib.Path(bus).parents[1], timeout=5)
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
    def __getattr__(self, name):
        if name.startswith("__"): raise AttributeError(name)
        return getattr(sys.modules[__name__], name)
    ops_module_name = __name__
    digest_sources = "the telemetry store and routing config"
    @property
    def root(self): return ROOT
    def status_file(self, root): return sr.status_file(root)
    def landed_file(self, root): return lp.landed_file(root)
    def land_ready_file(self, root): return _lstate.ready_path(root)
    def telemetry_file(self, root): return telemetry.db_path(root)
    def north_star_day(self, now):
        return (reports.as_utcnow(now).astimezone(reports.operator_tz()).date() - datetime.timedelta(days=1)).isoformat()
    def north_star_line(self, now, day=None):
        day = day or self.north_star_day(now)
        rows = reports.daily_rows(root=ROOT, now=datetime.datetime.fromtimestamp(now, datetime.timezone.utc), days=3, tele=tele())
        row = next((r for r in rows if r.get("day") == day), None)
        return reports.north_star_line(row) if row else f"north {day} no reading"
    @property
    def done_push(self):
        return recipient
    @property
    def land_share(self):
        from swarm.addons import land_share
        return land_share
    @property
    def archive(self):
        from swarm.core.landing import archive
        return archive
    @property
    def queue_groom(self): return _groom
    def load_routing(self): return sw.load()
    # hooks of core/refill
    def host_file_brief(self, task): return swarm_run.host_file_brief(task)
    def load1(self): return os.getloadavg()[0]
    def live_sessions(self): return recipient.crss_live(crss=str(CRSS), run_notice=recipient.run_notice, timeout=20)[0] or set()
    def wake(self, session, msg, no_bus_mirror=False): return recipient.crss_send(str(CRSS), recipient.run_notice, session, msg, timeout=20, no_bus_mirror=no_bus_mirror)
    def unowned_names(self): return _queue.unowned(sw.load())
    def repo_name(self, cwd): return _queue.repo_name(cwd, env=self)
    def base(self, tid): return _queue.base(tid)
    def review_id_collision(self, root, rid, cwd, repo=""): return _queue.review_id_collision(root, rid, cwd, repo)
    def drop_rows(self): return _requeue.scan(root=ROOT, days=2)
    def requeue_rows(self, rows):
        def add(root, file, tid):   # lane: any, never a pin on a lane that is off; a model no eligible lane serves is dropped, not stamped onto the requeue
            text, names = file.read_text(), self.unowned_names()
            cwd = re.search(r"(?m)^cwd:[ \t]*(.+?)[ \t\r]*$", text)
            if cwd and names and (names & set(pathlib.Path(cwd[1]).parts) or self.repo_name(cwd[1]) in names): return 1, "unowned repo"   # as queue.add_brief
            out = re.sub(r"(?m)^lane:.*$", "lane: any", text, count=1)
            file.write_text(drop_unserved_model(out, tid, self.load_routing()))
            return _requeue.default_add(root, file, tid)
        return _requeue.requeue_needs(rows, root=ROOT, conf=sw.load(), dry=DRY, add=add)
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
        from swarm.core.landing import archive
        return archive.hook(root)
    def tidy_repos(self, R=None, extra=()): return tidy_repos(R, extra)
    def tidy_routing(self): return tidy_routing()
    def _tidy_run(self, st, dry=None, conf=None, now=None): return _tidy_run(st, dry, conf, now)

_ENV = _Hooks()

def drop_unserved_model(text, tid, conf=None):
    """A brief's `model:` line no eligible lane serves is dropped instead of stamped onto a requeue: the pin would sit unclaimed."""
    m = re.search(r"(?m)^model:[ \t]*(\S+)", text or "")
    if not m: return text
    from swarm.core.claim import model_served
    if conf is None:
        try: conf = sw.load() or {}
        except Exception: conf = {}
    lanes = (conf or {}).get("lanes") or {}
    if model_served(lanes, tid.split("-")[0], m[1]): return text
    return re.sub(r"(?m)^model:.*$\n?", "", text, count=1)


# The drop audit and the queue groom take the old modules they may not import from here.
def _fill():   # fill loads the config at import time, so it must stay lazy
    from swarm import fill
    return fill

def _groom_swarm(root):
    sw.ROOT = pathlib.Path(root)
    return sw

def _groom_reap(root, cwd, branches):
    if repo := tidy_repo_of(cwd): tidy_reap(repo, branches, root=root)

_requeue._HOOKS.update(ROOT=paths.ROOT, tool=paths.tool, history=_history, brief_reason=brief_reason, campaign=campaign,
                       routing=app.routing, sr=sr, lp=lp, rebase=rebase, dr=_history, lstate=_lstate, claim=_claim,
                       fill=_fill)
_requeue.ROOT, _requeue.routing, _requeue.lp, _requeue.rebase = paths.ROOT, app.routing, lp, rebase
_groom._HOOKS.update(swarm=_groom_swarm, run=lambda root: app.runner(), fill=_fill, telemetry=telemetry, reap=_groom_reap)

def tele():
    """The one telemetry module, pointed at the (test-movable) ROOT."""
    from swarm.core import telemetry
    if telemetry.ROOT != ROOT: telemetry.ROOT = ROOT
    return telemetry

def runway_flags(st, text):
    """Prepaid balances under 3 days at 7-day burn go to the exceptions list."""
    for w in _operator.runway_warnings(text, datetime.datetime.now(datetime.timezone.utc)):
        flag(st, "runway " + w)

def _bind_env(fn):
    def duty(*a, **k):
        k.setdefault("env", _ENV)
        return fn(*a, **k)
    duty.__name__, duty._orig = fn.__name__, fn
    functools.wraps(fn)(duty)
    return duty

for _name in ('health', 'land_table', 'land_rate_line', 'invariants', '_box_alarm', 'boxload_alarm', 'quota_probe_tick', 'telemetry_tick', 'sync_docs', 'land', 'training', 'groom_conf', 'groom', 'groom_file', '_groom_repos', '_reconcile_queued', '_groom_mains', 'groom_unreviewed', '_groom_unreviewed', 'landing', 'no_change_streaks', 'deploy_companion', 'drift_skip', 'drift_swarm', 'verify', 'newest', '_gather_base', 'gather', 'gather_live', 'reflog_tips', 'pin_tidy', 'pin_dirty', 'archive_ignored', '_landed_info', 'landed_notify', 'push', 'status_now', 'notify_once', '_missing_sessions', 'watch_causes', 'watch', 'heartbeat', 'brief_bounces', '_waits', '_quota', '_onset', 'doctor', 'ask_held', 'cap_rate', 'slowed', 'pool_used', 'pool_held', 'queue_wait_min', 'provider_park', 'quota_ahead', 'spiking', 'cap_events', 'lane_facts', '_off_now', 'rebalance', 'save_caps', 'lift_holds', '_below_floor', 'tune', '_step_log', 'tidy_conf', 'tidy_roots', 'tidy_safe', 'tidy_briefs', 'tidy_statuses', 'tidy_base', 'tidy_merged', '_facts', '_fact_note', '_facts_flush', '_proof_neg', '_proof_neg_flush', '_branch_tip', '_landed_proof', '_tidy_candidates', '_tidy_statuses', '_tidy_proof', 'tidy_picked', 'tidy_changes', '_pass_ref_sha', 'tidy_wt', 'tidy_scan_wt', 'tidy_busy', 'tidy_routing', 'tidy_repos', 'tidy_reconcile', 'tidy_leftover_dir', 'tidy_committed', '_tidy_pressure', '_TidyRun', '_TidyContext', '_tidy_discover_repos', '_wt_ct', '_tidy_known_paths', '_tidy_run', 'tidy', 'tidy_repo_of', '_queued_briefs', 'tidy_reap', '_reap_scratch', 'sweep_queue_counts', 'sweep_restart', 'sweep_offload_count', 'sweep_merges_per_hour', 'sweep_paid', 'sweep_work_bytes', 'sweep_work_fmt', 'sweep_queue_briefs', 'sweep_public', 'sweep_lane_match', 'sweep_idle_lane', 'sweep_finished_unmerged', 'sweep_flag', 'north_star', 'sweep_line', 'queue_low_wake', 'insight_since', 'insight', 'rv_findings', 'lane_findings', 'wait_findings', 'frame_ab', 'noop_finding', 'noop_lane_findings', 'claude_finding', 'lane_table_rows', 'insights', '_landed_set', 'asks_closed', 'open_rows', 'repo_of', 'repo_name', 'bounded', 'brief_text', 'row_busy', 'seen', 'loop_outcome', 'add_brief', 'model_loop', '_row_status', 'said_done', 'row_work_exists', 'queued_count', 'queue_target', 'lanes_with_room', 'queue_floor', 'intake', 'draft_slot', 'draft', '_draft', 'ask_step_blocked', 'backfill', 'fillmod', 'surge_used', 'surge_done', 'active_surge', 'next_surge_id', 'sweep_states', '_sweep_pending', '_floor', 'standing_fill', 'surge', '_surge', 'covered', '_row_age_h', 'brief_work_exists', '_has_successor', '_stuck_line', '_notify_stuck', '_allow_nochange_answered_job', '_tried_lanes', 'requeue', 'pinned_watchdog', '_brief_cwds', 'proof', 'checked', 'edit_ledger', 'close_row', 'fold_duplicates', 'reconcile', 'supply_lanes', 'vendored', 'marked', '_pass_branches', '_touched_since', 'supply_repo', 'supply'):
    globals()[_name] = _bind_env(globals()[_name])
del _name


class _Env:
    """Live view of this module's globals plus _ENV's hooks, for owner functions taking env."""
    def __init__(self, mod, flat, hooks):
        self._mod, self._flat, self._hooks = mod, flat, hooks
    def __getattr__(self, name):
        if self._hooks is not None and hasattr(self._hooks, name): return getattr(self._hooks, name)
        return getattr(self._mod, name) if self._mod is not None else self._flat[name]
for _name in ("paid_guard", "review_fixes", "credit_todo_clear", "deps_merge", "upgrades", "self_improve", "speed_trial", "due", "drops_duty", "drops_neverland", "pulse_snapshot", "lane_bench", "digest"):
    globals()[_name] = _addon_duty("swarm.addons.operator", _name)
for _name in ("feedback", "failures_digest", "lane_silent"):
    globals()[_name] = _addon_duty("swarm.addons.feedback", _name)

_guard = _LazyBound("swarm.addons.operator", "guard_duty")
SLOW_DUTY_S = 60
CPU_DUTY_S = 30
TICK_BUDGET_S = float(os.environ.get("SWARM_OPS_TICK_BUDGET_S", "540") or 0)   # one tick's soft wall budget; slow duties resume next tick
TICK_ALWAYS = frozenset(("paid_guard", "credit_todo_clear", "config_check", "health", "telemetry_tick", "pulse_snapshot", "status_snap", "digest", "quota_probe_tick", "tidy", "refill", "supply", "standing_fill"))   # tidy keeps its hourly schedule and the queue supply duties keep the floor even when slow duties eat the budget
def guard_duty(st, duty, day=None):
    """The shared guard, timed: all three passes (tick, train, tune) run their steps through here."""
    def streaks():
        try:
            errs = st.get("errkeys", {}) if isinstance(st, dict) else {}
            return sum(r.get("streak", 0) for k, r in errs.items() if isinstance(r, dict) and k.split(" ", 1)[0] == duty.__name__)
        except Exception: return 0
    wall, cpu, before, raised = time.monotonic(), sum(os.times()[:4]), streaks(), False
    try:
        return _guard(st, duty, day)
    except BaseException:
        raised = True; raise
    finally:
        took = time.monotonic() - wall
        cpu_s = sum(os.times()[:4]) - cpu
        if not DRY:
            try:
                tele().log_step(duty.__name__, took, cpu_s)
                telemetry.record_usage("duty", duty.__name__, took, raised or streaks() > before)   # the guard swallows the error and lengthens its streak
                if took > SLOW_DUTY_S or cpu_s > CPU_DUTY_S: log_line(duty.__name__, f"took {took:.1f}s cpu {cpu_s:.1f}s")
            except Exception as exc: logging.getLogger(__name__).debug("step log failed: %s", type(exc).__name__)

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
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(d, "--no-optional-locks", *a, text=True, errors="surrogateescape", stdin=subprocess.DEVNULL)
    return r.stdout if r.returncode == 0 else None
def du(p):
    """Disk bytes under p; du does not follow symlinks."""
    out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True).stdout.split()
    return int(out[0]) * 1024 if out else 0
def pin(repo, name, tips):
    """Keep each tip as refs/swarm-pruned/<id>/<n> (never overwrites); False if any step fails."""
    n0 = len((gq(repo, "for-each-ref", "--format=%(refname)", f"refs/swarm-pruned/{name}/") or "").split())
    return all(run("git", "-C", repo, "update-ref", f"refs/swarm-pruned/{name}/{n0 + i}", sha)[0] == 0 for i, sha in enumerate(tips))
def niced(*cmd):   # ionice only where present (same guard as the runner), nice always
    return run(*(["ionice", "-c3"] if shutil.which("ionice") else []), "nice", "-n", "19", *cmd)
def rmtree(p):   # regenerable-dir removal, niced so it never competes with the ops loop for io
    return niced("rm", "-rf", str(p))[0]

def jsave(p, data):
    json_save(p, data)

ADDON_DUTIES = {   # these run only when ops.addons names their group
    "operator": ("credit_todo_clear", "deps_merge", "upgrades", "self_improve", "speed_trial", "due", "drops_duty", "pulse_snapshot", "status_snap", "lane_bench", "digest"),
    "feedback": ("feedback", "failures_digest", "lane_silent")}

def duties():
    """The duties of one tick, in order: persist finished jobs before grooming, landing or tidy can exhaust the pass.

    The PULSE refreshes (status_snap, pulse_snapshot) run first, before even the possibly long
    telemetry_tick, and telemetry_tick and digest run before the slow grooming/landing/drops
    steps, so a long step cannot leave telemetry or PULSE.md stale; tidy is always too, so slow
    duties cannot defer its hourly sweep off its schedule.
    quota_probe_tick (the job-server reading, taken each tick, and the hourly quota probe) is also always and runs before the
    possibly slow pulse/telemetry passes, so a budget-starved or long tick still takes the reading.
    The queue supply duties (refill, supply, standing_fill) are always too: when the telemetry and PULSE passes eat the
    budget, the rotating rest would otherwise leave them unrun for many ticks and drain the queue."""
    on = settings.get("ops.addons")
    off = {*settings.get("ops.duties_off"), *(d for group, names in ADDON_DUTIES.items() if group not in on for d in names)}
    return [d for d in (paid_guard, credit_todo_clear, config_check, health, quota_probe_tick, status_snap, pulse_snapshot, telemetry_tick, digest, groom_file, requeue, pinned_watchdog, sweep_states, refill, supply, standing_fill, backfill, surge, reconcile, groom, groom_unreviewed, landing, review_fixes, landed_notify, push, status_now, verify, deps_merge, upgrades, self_improve, speed_trial, feedback, due, tidy, brief_bounces, insights, regress, drops_duty, drops_neverland, sweep_line, queue_low_wake, watch, lane_bench, failures_digest, lane_silent)
            if d.__name__ not in off]

def config_check(st):
    """Report when routing.load fell back to its newest good backup."""
    try: routing.load(strict=True)
    except SystemExit as e: flag(st, f"{e}; the swarm runs on the newest good backup")

def regress(st):
    """Regression alarms: hourly rows, compare against the 7-day baseline, alert the owner. ALERT ONLY."""
    from swarm.addons import regress as _reg
    return _reg.run(root=ROOT, dry=DRY)

def run_duties(st, ds=None, budget=None, day=None):
    """Run one tick's duties: refresh and core duties always run first, then the rest up to the soft wall budget.
    tidy is always too, so its hourly sweep keeps its schedule even when earlier duties exhaust the budget.
    The budget covers the rest duties' own time: when the always duties alone take longer than the budget (a slow
    telemetry or pulse pass), the rest still get their full share each tick instead of only the first one, so no
    duty waits many ticks behind the always pass. A tick that runs out of budget logs which duty comes next and
    resumes there on the next tick."""
    ds = list(duties() if ds is None else ds)
    budget = TICK_BUDGET_S if budget is None else budget
    day = day or time.strftime("%F", time.gmtime())
    always = [d for d in ds if d.__name__ in TICK_ALWAYS]
    rest = [d for d in ds if d.__name__ not in TICK_ALWAYS]
    idx = (int(st.pop("_tick_next", 0) or 0) % len(rest)) if rest else 0
    ordered = always + rest[idx:] + rest[:idx]
    rest_started, rest_done = None, 0
    for i, duty in enumerate(ordered):
        if i >= len(always):
            if rest_started is None: rest_started = time.monotonic()
            if budget and rest_done and time.monotonic() - rest_started > budget:
                st["_tick_next"] = (idx + rest_done) % len(rest)
                log_line("tick", f"budget {budget:g}s reached; {len(ordered) - i} duties deferred, next {duty.__name__}")
                return
        line = guard_duty(st, duty, day)
        if i >= len(always): rest_done += 1
        already_logged = st.pop("_tidy_logged", False) if duty is tidy else False
        if line and not already_logged: log_line(duty.__name__, line)
        put("ops_state.json", json.dumps(st))
    st.pop("_tick_next", None)

def main():
    with open(ROOT / ".ops_loop.lock", "w") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError: return print("ops_loop already running")
        st = jload(ROOT / "ops_state.json", {})
        if (ROOT / "tune_state.json").exists(): st = {k: v for k, v in st.items() if k not in TUNE_KEYS}   # they live there now
        st["exceptions"] = []
        run_duties(st)
        st["recent"] = st.get("recent", {}) | jload(ROOT / "train_state.json", {}).get("recent", {})
        keep_recent(st, jload(ROOT / "tune_state.json", {}).get("exceptions", []))
        put("OPS_EXCEPTIONS.md", "".join(f"- {x}\n" for x in st["recent"])); put("ops_state.json", json.dumps(st))

_TUNE_REFILL = False

def refill(st):
    """Queue work from open ASKS rows and dropped jobs when the queue runs low (core/refill)."""
    return _refill.run(env=refill_env(), with_reviews=not _TUNE_REFILL)

def refill_tune(st):
    """Refill from the 5-min tune pass, so a queue under its floor refills in minutes, not at the next 30-min tick.

    Same duty and gates as refill; only the receipt is quieter: a pass that queued nothing logs
    nothing here (the long pass still logs every line), so six passes an hour add no full-queue noise.
    The review scan is groom_unreviewed's own duty (the long tick); the 5-min pass skips it."""
    global _TUNE_REFILL
    _TUNE_REFILL = True
    try: line = refill(st)
    finally: _TUNE_REFILL = False
    if "; rows " not in line: return ""
    m = re.search(r"; rows (\d+): .*?; leftovers (\d+): .*?; unlanded (.*?); skipped ", line)
    if not m: return line   # receipt shape drifted from core/refill.run: log it rather than hide it
    return line if int(m[1]) or int(m[2]) or m[3] != "-" else ""   # log only a pass that queued something

def refill_env():
    """The live view of this module plus _ENV's hooks that core/refill takes as env."""
    return _Env(sys.modules[__name__], globals(), _ENV)

def cli(argv):
    """Pick the pass from argv; unknown arguments stop before acting."""
    import argparse
    ap = argparse.ArgumentParser(prog="swarm ops", allow_abbrev=False, description="Swarm maintenance. With no argument: one full pass, for real.")
    which = ap.add_mutually_exclusive_group()
    which.add_argument("--train", action="store_true", help="landing pass only")
    which.add_argument("--tune", action="store_true", help="lane cap pass only")
    ap.add_argument("--dry", action="store_true", help="print what a pass would do, change nothing")
    a = ap.parse_args(argv)
    return tune if a.tune else land if a.train else main
