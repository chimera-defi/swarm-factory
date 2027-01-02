"""The queue runner: start, watch and finish jobs (format of a brief: README.md). `swarm run` is what swarm.service starts.

The helpers that still live at the top of the repository may not be imported from the package, so the composition
root (the `swarm` script) hands them to wire(). The core modules read them as attributes of this module."""
import os, shutil, signal, socket, subprocess, sys, threading, time, urllib.request

from swarm.core import brief as _brief, claim, execute as _execute, gates, pools, reviews, jobproc as _jobproc, worker as _worker, worktree as _worktree
from swarm.core.contexts import RunnerContext, from_run_module
from swarm.core import brief as brief_reason, prompt as frames, release as deploy, settings
from swarm.core.config import NOOP_RETRY_LINE, load, noop_expected, reexec_uv, retry_brief, retry_lane
from swarm.core.config import save_routing as _save_routing
from swarm.core.privacy import secret_value
from swarm.core.quota import lane_windows, meter_line, meter_stale, recheck_s, reset_window, window_of
from swarm.boxes import group as _box_group, offload as _offload, pins as _pins

_OWNERS = (pools, reviews, gates, claim, _worktree, _pins, _offload, _box_group, _execute, _worker)

from swarm.core.pools import (
    _run, R, LANES, cap, active, paused, starts, METER, METER_RESET, look_after, gated, lane_stops, conc_backoff,
    hold_causes, backoff, held_at, BAL, PAID, METER_TRIED, STOPPING, meter, lock, _used, _PASS, claim_pass, _pass_d,
    _memo, _paid_stamp, _PAUSES, BOX_LIMIT_S, FREE_LIMIT, _GO_WINS, _RATE_429, _NUM, BOOST_ERR, _lane_name_of,
    pooled, _keys, api_key, clean_env, gateway_conf, pool_key, offload_key, key_forms, scrub, ZDR_HEADER, ZDR_ENV,
    ZDR_NO_PROVIDERS, zdr_lane, zdr_guard, zdr_headers, zdr_env, RETRY_TAIL, fw_lane, fw_session_id, ZDR_ERROR,
    zdr_refused, lane_row, configure, _prefixed_model, boost_model, _tier_model, task_priority, tier_plan, is_429,
    pool_models, boost_of, pool_model, boost_failure, JOB_CONFIG, _ancestor_chain, identical_pair_dirs,
    claude_entries_without_identical, pair_drop_all, CODEMODE_BATCH, CODEMODE_EXPERIMENTAL, SPOTLIGHT_PLUGIN,
    codemode_arm, spotlight_arm, model_limit, model_options, pool_config, pool_env, pool_env_attempt, pool_hold,
    free_reset, box_key, box_limited, limit_box, save_pauses, lane_hold_until, BALANCE_CAUSES, balance_held,
    hold_active, load_pauses, vercel_used, _body_reset, _quota_rows, _quota_row, quota_ratio,
    over_quota_target, operator_read_at, meter_frac, _price_mult, starts_used, window_used, pool_count, eff_cap,
    _eff_cap, wants_slot, _wants_slot, slot_cap, _slot_cap, paid_halted, _paid_halted, daily_limit, job_cost_cap,
    parse_cost, job_over_cap, used_up, pool_members, _pool_open, pool_fair, pool_peers, plan_usd, over_go,
    _lane_unavailable, pool_yield_targets, _pool_yield_targets, pool_yield, _pool_yield, _pool_member_can_start,
    pool_can_take, go_plan_lane, long_hold_backed, go_ok,
)
from swarm.core.reviews import (
    HEADER_KEYS, REVIEW_ID, brief_key, NOT_THE_WORK, job_key, BRANCH_ROW, target_key, nochange_keys, nochange_seen,
    remember_nochange, rv_target, review_target_present, reviewed_branch, report_verdict, review_verdict_seen,
    dir_names, _batch_members, batched_reviews, _has_review, review_exists, _review_lane, same_model, _ok_rows,
    _ok_rows_at, ok_job_ids, job_succeeded, patch_id, train_tested, _DOC_DIR, _PROTECTED_DOC, _git_read, _sensitive,
    sensitive_diff, _prose, _CODE_SMELL, docs_only_diff, changed_lines, _shrink_arm, docs_review_skip, tiny_review,
    repo_unowned, queue_review, queue_branch_review, _REBASE_SUFFIX, review_patch_seen, brief_review,
    _reviewed_recent, reviewed_branch_recent, queue_tested_reviews, repo_root, landed_names, worked_bases, _worked,
    _worked_in, branch_landed, record_reviewed, lands_only_prose, re_review_due, _NAMED_CONFLICT, resolver_target,
    _REVIEW_STEM, _RETRY_ROUND, _END_STATUS, _ended_at, ended_ids, _FAILISH, last_statuses, _cli_target,
    running_review_siblings, _SKIP, _superseded_review, skip_reason, _skip_key, _skip_reason,
    _SKIP_REFS, _git_link, _ref_stats, _skip_refs,
)
from swarm.core.gates import (
    RULINGS, _stamp_iso, report_only_diff, reviewable_diff, named_report_file, WRITE_ASK, named_output,
    UNREADABLE_REVIEW, review_unreadable, BLOCKED_LINE, BLOCKED_VERDICT, MISSING, _blocked_verdict_line,
    _report_blocked_verdict, blocked_report, _HOST_MISSING_WORD, _HOST_PATH, _SKIP_HOST_ROOTS, _host_data_missing,
    READ_ONLY_REVIEW, _note_only, BATCH_VERDICT, _batch_verdicts, report_review, _short_verdict, frame_context,
    output_line, LEAVE_BEHIND, report_commit_line, search_hygiene, CHECK_ENV_PREFIXES, CHECK_ENV_EXACT, CHECK_ANSI,
    CHECK_FAILURE, CHECK_DURATION, CHECK_UUID, CHECK_ADDR, check_env, run_check, check_failures, link_check_deps,
    check_on_box, run_check_box, check_fails_on_base, committed_report, output_path, missing_output_detail,
    output_gate, accept, REQUEUE_TARGET_PREFIX, REQUEUE_ROUNDS, requeue_target, REDO_MARK, dropped_target,
    target_landed_or_dropped, requeue_once, revise_failed, gate_requeue, NO_CHANGE, NOT_FOUND, NOOP_REPORT,
    report_noop, empty_ok, ask_report_written, noop_task, rulings_done, CODE_FILE, REPORT_DOC_ASK, committed_only_md,
    CHECK_NOT_RUN, ask_answered, build_noop, no_work_brief,
)
from swarm.core.claim import (
    _git, _opts_key, normalize_text, normalize, move, diff_limit, _want, lane_brief_mine, kept_pin, box_may_take,
    left_to_pool, park, parallel_repo, parallel_task, write_files, _repo_top, overlapping_taken, _REPORT_PATH,
    read_only_job, repo_slot, _cap_reason, _overlap_reason, repo_block_reason, _cooling_reason, _model_family_ok,
    _pin_family_may_take, wrong_type, _own_skip, _after_skip, _ENDED, after_dead, ended, after_block, taken_slots,
    DRAIN_LIMIT, drain_limit, draining, awaited_children, drain_tail, _pend_dead, _host_held, _hold_reason,
    _box_wait, blocked_detail, queue_reasons, queued_block, _queue_files, _brief_findings, _reserved_briefs, take,
    _prepare_brief, _set_refuse_why, _take_scan, REVIEW, GENERIC, NOCHANGE_OK, _NEEDS_TOOLS, _BASE_REF, _REPO,
    unpinned, repo_path, public, brief_private, public_brief, _public_brief, public_reason, public_start_reason,
    queue_brief, _box_first, _api_review_retry, delivery_brief, _delivery_brief, _delivery_ready, _delivery_asking,
    delivery_first, lane_refuses_brief, small_edit_brief, _RV_RANGE, _rv_commit, _rv_candidates, _rv_branch_retarget,
    rv_retarget, subq_diff, subq_diff_over, _review_target_branches, box_branches, _REF_GLOB, listed_refs,
    local_refs_named, rv_no_diff, queue_order_key, tier_of, priority_of, aged_priority,
    _RV_COMMITS, _RV_COMMIT_TTL, _RV_DIFF_RECENT, _RV_DIFF_TTL,
)
from swarm.core.worktree import (
    _head_branch, prior_branch, default_branch, review_rebase, branch_worktree, owns_worktree, main_worktree,
    stray_shared_commit, stray_marker, rewrite_brief_paths, shared_snapshot, WROTE, wrote_shared,
    stray_shared_change, pr_only_repo, seed_cache, worktree, release_finished_worktree, _only_build_ignored,
)
from swarm.boxes.pins import (
    PATH_END, HOME_PATH, _HOST_TOOL_WORDS, _host_tools, BRANCH_MERGE, HOST_WORDS, PRIVACY_HEADER, _unnegated,
    host_tool_hit, SCAN_ID, kind_prefix, _secret_path, SECRET_TEXT, SHIP_MAX, SHIP_JOB_MAX, _shippable, _HB, _gstate,
    _needs, _ls, _HB_ANY, _git_state, _ls_files, _via_symlink, box_ships_file, output_outside, _need_reason,
    host_need, LIVE_NOTICE, pin_text, named_mentions, mention_unread, box_ships_report, _NEGATED, _NOT_NEEDED,
    _DOUBLE_NEG, _negated, WRITE_MENTION, _READ_ONLY, _READ_AFTER, _NOT_RO, _says_read_only, _clause,
    _write_noun_or_command, _write_reaches, _writes, reads_only, brief_writes, _READ_NEED, brief_reads, _output_is,
    box_denied, _system_path, _in_bounds, ships_ref, ship_over, done_reports_named, BOX_REPORTS, box_report,
    _inside_repo, write_ok, write_targets, box_brief, HOST_SAID, REF_READS, _REF_GLOB_CARRY, _CODE_USE, _live_words,
    _live_globs, _OUTPUT_HEADERS, _declared_roots, _produced, _folder_boxable, live_file_named, _at, _why, host_pin,
    host_file_brief, same_path_brief, _paths, _folder_pin, ref_reads_pin, _paths_uncached,
)
from swarm.boxes.offload import (
    HOST, BOX_LEFT, BOXED, BOX_FAILS, BOX_DELETE, BOX_WAIT, BOX_FULL, SSH_DIDS, OWN, ssh_did, stop_box, _scrub_box_error,
    _sched, host_reserved, host_slot, _HOST_ONLY_CACHE, HOST_ONLY_TTL, _host_only_key, host_only_reason,
    _host_only_reason, host_only, host_why_line, host_wait, job_slice, _TEST_FILE, _TEST_GLOB, _BIG_SUITE,
    _RUN_TESTS, _BARE_PYTEST, _HOST_TESTS, _HEAVY_RENDER, _HEAVY_COMPUTE, _PYTEST_WITH_FILE, _FULL_PYTEST,
    _pytest_command, brief_heavy, heavy, _registry, _draining_restart, _open_ok, _configured, boxes_configured,
    a37_only, ssh_admit_why, ssh_down, agent37_open, no_box_answers, heavy_host_hold, ssh_open, ssh_only_task,
    ssh_admit, box_available, other_box_open, box_free_limit, box_slot_free, offload_why, SshBusy, ssh_first,
    box_private_ok, box_guards, box_candidate, to_any, give_back, box_take, host_busy, live_ok, devin_ok, box_urgent,
    _A37Slots, A37_SLOTS, ship_done_reports, _put_key, PROBE_WAIT_S, PROBE_TRIES, _box_file, _box_meta, _write_box,
    _save_box_setup, _save_box, _valid_box_record, box_record, _box_records, attach_boxes, _drop_box, _free_box,
    _release_group_members, reattach_boxes, _reattach, land_writes, group_public_only, BOX_LANE_KEYS,
    HAMSTER_BOX_SECRETS, box_routing, _job_keys, ssh_may, provider_names, _own_providers, _provider_order, BoxRun,
    _sandbox_order, _sandbox_collect, _member_lands, sandbox_once, _left_running, sandbox_run, stream_error,
    keep_box_log, LAND_BOX_NOTE, box_land_note, _REPORT_KIND, _ANSWER_ASK, full_report, box_block_reason,
    host_path_reason, _scratch_tree, _bring_scratch_back, _drop_scratch, _NOT_EARLY, _offload_host_reason,
    _offload_admit, _offload_model, _offload_inputs, _box_command, _offload_claim_groups, _offload_box_result,
    _offload_commit_error, _offload_ssh_busy, _offload_error, offload, _offload_job, spend_pace_month, care_checks,
    a37_api, a37_watch, a37_sweeper, HOST_FAULT, JOB_SLICE, disk_low, host_fault, _meminfo, mem_avail, mem_floor_kb,
    mem_ok, mem_cap_kb, host_mem_ok, host_hold, host_floor, devin_floor, load_limits, host_jobs_max, host_full,
)
from swarm.boxes.group import (
    _log, group_max_jobs, group_key, _risky, _entry, _plain, _eligible, group_claim, group_release, group_open,
    group_finish,
)
from swarm.core.execute import (
    log_text, reset_tree, CommitError, COMMIT_S, _pre_untracked, _unchanged_pre, commit_all, tier_next, quota_hold,
    activity, search_hint, TRAILER_LINE, _trailer_block, _model_words, fix_message, rewrite_trailers, used_model,
    _submitter, _post_stuck, notify_stuck_owner, resolver_src, point_resolver_src, _preflight_brief, _preflight_job,
    receipt, status_rows, restart_stopped, fail_cause_of, cont_capped, unstage_pins, OOM_HINT, park_brief, save_wip,
    original_brief, _record_states, close_job, restart_row, _stop_lock, stop_job, on_term, STOP_S, stop_all,
    stop_watch, SETTLED, recover_taken, _task_db, _task_project, _iso_ts, _task_open, _TASK_STEPS, _task_step,
    _task_end, tier_line, spawn_owner, spawn_by_line, orig_header_lines, split_done,
)
from swarm.core.worker import (
    GIT_TIMEOUT, WORKTREE_ADD_TIMEOUT, _lane_conf, write_settings, _write_json, _scrub_files, _patch_settings,
    note_shas, _stamp_tests, note_resources, _release, _cont_target, MODEL_NOT_FOUND, _mark_model_lane, _tokens,
    _last_box, _receipt_facts, _crss_has, _crss_own, keeps_session, session_live, _crss, session_receipt,
    run_session, media_step, job_fixed, job_local, job_tail, job_prompt, _wrap_cmd, _job_env, _record_model,
    _job_type, _spotlight_env, _job_pair_dedupe, _opencode_attempt, _tool_job, _job_tmp, _token_cap, _step_tokens,
    _command, _run_attempt, _release_pre_group, run, _emit_receipt, all_lanes_tried, _mark_tried, _next_lane,
    _lane_family, _next_lane_family, _queue_next, _route_other_lane, _ready, _claim, _claim_scan, _launch, _observe,
    _hold_backoff, _drop_reviews, _finish, _finish_target, worker, report_drop_verdict, drop_source_branch,
    close_drop_report_job, RATE, OUTAGE, CREDITS, PROVIDER_ERR, RESET,
    RESET_AT, OC_STREAM_ERR, QUOTA, CONCURRENCY, OC_MODEL, FINAL_ERR, _ends_run, ANSI, BLOCK, PRIV_REPORT_PATH,
    PROVIDER_RETRIES, provider_retries, provider_matches, tried, fast_tried, fast_nowork_n, _retries_root, live,
    SESSIONS, holds, cooling, idle_why, skip_by, skip_yields, refuse_why, privacy_told, skip_counts, REFUSE_ORDER,
    skip_line, reset_s, base, base_all, round_of, git, note, stuck, final_process_error, _model_match,
    provider_error_lines, _retry_error, free_limit_line, tool_errors, model_tool_run, quota_lane_only, quota_check,
    _tree_base, key_in_tree, _changed_names, priv_report_in_tree, drop_report, cancel_requested, cancel_why,
    end_cancelled, has_scopes, track, untrack, live_jobs, job_unit, kill_job, job_strays, reap_job, stuck_s, load_tried, oom_seen,
    _sync_provider_retries, _save_provider_retries, provider_retry, provider_requeue, plan_used, stall_s, stall_note,
    dump_idle_lanes, _refusal_throttle, _refusal_lock, _refusal_log_path, _rotate_refusal_log, record_slot_refusal,
    dump_skip_counts,
)
# Worker helpers callers reach through `run` once worker.py defines them (a branch may add one before this module lists it).
for _name in ("job_strays", "reap_job"):
    if hasattr(_worker, _name):
        globals()[_name] = getattr(_worker, _name)

from swarm.core.jobproc import (
    scope_name, scope_oom, scope_rc, job_popen, _proc_stat, cgroup_dir, cgroup_stats, cgroup_oom_kills, tree_stats,
    PAGE_KB, CLK_TCK, ResSampler,
)
from swarm.core.brief import (
    KEYS, MAX_BRIEF, PRIV_REPORT, PRIV_REPORT_REL, SESSION_RE, FRONTMATTER_NOT_CLOSED, NO_CWD, FEWER_LINES,
    EMPTY_TASK, FIRST_LINE, SECOND_LINE, CWD_NOT_DIR, BAD_SESSION, PRIVACY_HIT, CONF_LOADER, REPO_CANDIDATES,
    HEADER_RE, FIXES, CAUSES, _LEGACY, Brief, FORBIDDEN, _BRANCH, named_branches, allowed_text, FILE_TOKEN,
    WRITE_VERBS, READ_VERBS, NEGATED, HAS_NOUN, _file_tokens, _intent_line_tokens, body_write_files, _ASK_ID, ask_id,
    parse_headers, ROUTING_KEYS, lift_headers, _parse_brief, BRIEF_CACHE_LIMIT, _BRIEF_CACHE, _PRIVACY_SCAN_CACHE,
    _FINDINGS_CACHE, _BRIEF_CACHE_LOCK, PRIVACY_SCAN, _brief_cache_key, _brief_cache_trim, without_retry_note,
    _read_brief_entry, _read_brief_cached, _privacy_scan_cached, _findings_cached, _invalidate_brief_cache, options,
    review_sha, same_commit, parse, render, _privacy_hit, _key, first_line, second_line, session_reason, findings,
    header_reason, named, cause, fix, DELIVERABLE_RE, DELIVERABLE_LINE, REPORT_DELIVERABLE_LINE,
    with_deliverable_line, deliverable_warning, HOST_PATH, URL_TOKEN, PRIVATE_HEADER, outside_host_paths,
    host_data_warning, private_host_warning, unreadable_host_paths, unreadable_host_error, problems, is_checkout,
    _bad_branch, repair, _git_text, _repo_candidates, _common_git_dir, _has_branch, worktree_repo, repair_cwd,
    brief_text, _REVIEW_CHAIN, _CHAIN_BASE, repeat_bounce, brief_bounces,
)


def wire(**helpers):
    """Take the helpers, point every owner module at this one, read the config; returns the module. `import run` answers with it."""
    global QUEUE, TAKEN, DONE, OUT, WORK, S, stepped
    this = sys.modules[__name__]
    sys.modules["run"] = this   # a second copy would configure pools again and forget the running jobs
    globals().update(helpers)
    QUEUE, TAKEN, DONE, OUT, WORK = (ROOT / n for n in ("queue", "taken", "done", "out", "work"))
    for m in _OWNERS: m.configure(run_module=this)
    this.RULINGS = gates.RULINGS
    S = pools.R["schedule"]
    _load_globals()
    stepped = dict.fromkeys(pools.LANES, time.time())
    if not hasattr(this, "run_cmd") and not hasattr(this, "exec"):
        this.run_cmd = lambda cmd, *a, **k: subprocess.run(list(cmd), *a, **k)
    this.CTX = from_run_module(this)   # the typed runner context over this wired module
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
