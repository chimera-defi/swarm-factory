"""Direct, fully injected unit tests for swarm.addons.operator (no flat-module imports or live state)."""
import datetime as dt
import json
import pathlib
from pathlib import Path
import subprocess
import sys
import types
from types import SimpleNamespace

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm import ops_loop  # noqa: E402
from swarm.addons import feedback, operator  # noqa: E402

op = operator


def _sw(**sections):
    """The env's config access, holding only these sections."""
    return types.SimpleNamespace(load=lambda: sections)


def test_restartable_filters_stale_idle_sessions_and_owners_last(monkeypatch):
    monkeypatch.setattr(op.config, "site", lambda key: {"own_sessions": ["swarm-"]}[key])
    sessions = [
        {"name": "swarm-owner", "status": "idle", "version": "1.0", "sid": "owner"},
        {"name": "z-other", "status": "idle", "version": "1.0", "sid": "other"},
        {"name": "protected", "status": "idle", "version": "1.0", "sid": "protected"},
        {"name": "current", "status": "idle", "version": "2.0", "sid": "current"},
        {"name": "busy", "status": "busy", "version": "1.0", "sid": "busy"},
        {"name": "chrome", "status": "idle", "version": "1.0", "sid": "chrome"},
        {"name": "young", "status": "idle", "version": "1.0", "sid": "young"},
        {"name": "todo", "status": "idle", "version": "1.0", "sid": "todo"},
    ]
    got = op.restartable(
        sessions,
        "2.0",
        r"^protected$",
        "todo",
        lambda s: s["name"] == "chrome",
        lambda s: 100 if s["name"] == "young" else 3600,
    )
    assert [s["name"] for s in got] == ["z-other", "swarm-owner"]


def test_due_runs_only_registered_duties_and_uses_injected_operator_todo(tmp_path):
    rows = "*\toperator\trule-2\techo needs attention\n*\t-\tevil\ttouch pwned\n"
    ran, skipped, todos = [], [], []

    def run(*a, **kw):
        ran.append(a)
        return 0, "needs attention"

    env = types.SimpleNamespace(
        read=lambda p, default="": rows if str(p).endswith("DUE.tsv") else default,
        ROOT=tmp_path,
        DRY=False,
        sw=_sw(ops={"due_duties": ["rule-2"]}),
        _due_ask=lambda st, key: skipped.append(key),
        run=run,
        flag=lambda *a: None,
        todo=lambda key, text=None: todos.append((key, text)) or "added",
        post=lambda *a: None,
    )
    st = {}
    out = op.due(st, now="2026-12-24T00:00Z", env=env)

    assert "rule-2: added: needs attention" in out
    assert ran == [("bash", "-c", "echo needs attention")]
    assert skipped == ["evil"] and todos == [("rule-2", "needs attention")]
    assert st["needs"] == ["needs attention"]


def test_write_daily_digest_composes_only_injected_hooks(tmp_path):
    now = dt.datetime(2026, 12, 24, 6, 0, tzinfo=dt.timezone.utc)
    writes, seen = [], {}

    def pulse_artifact(got_now):
        seen["pulse_now"] = got_now
        return {"now": "2026-12-24 06:00Z"}, "PULSE BODY", "PULSE TEXT"

    def daily_digest_text(got_now, cost, d, body, loops=""):
        seen["digest_args"] = (got_now, cost, d, body, loops)
        return "DIGEST TEXT"

    env = types.SimpleNamespace(
        pulse_artifact=pulse_artifact,
        atomic_put=lambda name, text: writes.append((name, text)),
        DRY=False,
        daily_digest_text=daily_digest_text,
        cost_line=lambda day: "COST " + day,
    )
    assert op.write_daily_digest(now, loops="LOOPS", env=env) == "DIGEST TEXT"
    assert writes == [("PULSE.md", "PULSE TEXT"), ("DIGEST.md", "DIGEST TEXT"), ("reports/DIGEST_2026-12-24.md", "DIGEST TEXT")]
    assert seen["digest_args"] == (now, "COST 2026-12-24", {"now": "2026-12-24 06:00Z"}, "PULSE BODY", "LOOPS")


def test_digest_passes_loop_text_to_injected_writer(tmp_path):
    now = dt.datetime(2026, 12, 24, 2, 0, tzinfo=dt.timezone.utc)
    calls = []
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        loop_line=lambda st: "loops 3h 1:x",
        write_daily_digest=lambda got_now, loops="": calls.append((got_now, loops)) or "digest",
        DRY=False,
        sw=_sw(),
        run=lambda *a, **kw: (0, ""),
        HOME=tmp_path,
        flag=lambda *a: None,
    )
    st = {"loops": {"model:x": {"step": 0}}}
    assert op.digest(st, now=now, env=env) == "wrote digest; no operator alert"
    assert calls == [(now, "loops 3h 1:x")] and st["digest_file"] == "2026-12-24"


def test_role_names_come_from_site_config_and_missing_is_empty(tmp_path, monkeypatch, capsys):
    from swarm.core import config
    p = tmp_path / "routing.json"
    monkeypatch.setattr(config, "PATH", p)
    p.write_text(json.dumps({"site": {"launcher": "L", "coordinator": "C", "desks": {"swarm": "old-seat"}, "retired": {"old-seat": "new-seat"}}}))
    assert (config.role("launcher"), config.role("coordinator"), config.role("swarm")) == ("L", "C", "new-seat")
    p.write_text(json.dumps({"site": {}}))
    assert config.role("launcher") == "" and capsys.readouterr().err == "", "an unset role is off, not a fault"


def test_deps_merge_merges_only_a_branch_touching_lock_files(tmp_path):
    merges, views = [], []

    def git(repo, *a):
        return "uv.lock\n" if repo.name == "alpha" else "src.py\n"

    def run(*a, **kw):
        if a[:3] == ("gh", "pr", "view"):
            views.append(kw["cwd"].name)
            return 0, "OPEN"
        if a[:3] == ("gh", "pr", "checks"):
            return 0, ""
        if a[:3] == ("gh", "pr", "merge"):
            merges.append((kw["cwd"].name, a))
            return 0, ""
        raise AssertionError(a)

    env = types.SimpleNamespace(WS=tmp_path, git=git, LOCKS={"uv.lock", "package-lock.json"}, DRY=False, run=run)
    deps = {"deps": {"alpha": 1_700_000_000, "beta": 1_700_000_000}}
    env.sw = _sw()
    assert op.deps_merge(deps, env=env) == "" and not views, "off until a repo is listed"
    env.sw = _sw(ops={"deps_refresh": ["alpha", "beta"]})
    assert op.deps_merge(deps, env=env) == "" and not merges, "a listed repo gets its pull request, not a merge"
    views.clear()
    env.sw = _sw(ops={"deps_refresh": ["alpha", "beta"], "deps_merge": True})
    out = op.deps_merge(deps, env=env)

    assert out == "alpha deps merged"
    assert views == ["alpha"] and len(merges) == 1 and merges[0][0] == "alpha"
    body = merges[0][1]
    assert "--body" in body and body[body.index("--body") + 1].startswith("Tested:")


def test_deps_merge_opens_a_pr_for_a_lock_only_branch(tmp_path):
    pushed, created = [], []

    def git(repo, *a):
        if a[0] == "diff":
            return "package-lock.json\n"
        pushed.append(a)
        return ""

    def run(*a, **kw):
        if a[:3] == ("gh", "pr", "view"):
            return 0, ""   # no PR yet
        if a[:3] == ("gh", "pr", "create"):
            created.append((kw["cwd"].name, a))
            return 0, ""
        raise AssertionError(a)

    env = types.SimpleNamespace(WS=tmp_path, git=git, LOCKS={"uv.lock", "package-lock.json"}, DRY=False, run=run,
                                sw=_sw(ops={"deps_refresh": ["alpha"], "deps_footer": "signed"}))
    assert op.deps_merge({"deps": {"alpha": 1_700_000_000}}, env=env) == "alpha PR opened"
    assert created and created[0][0] == "alpha" and created[0][1][-1].endswith("\n\nsigned")
    branch = created[0][1][created[0][1].index("--head") + 1]
    assert ("push", "-q", "-u", "origin", branch) in pushed


def test_fb_stems_reads_live_dirs_and_status_through_injected_path(tmp_path):
    for dirname, stem in (("queue", "bf-fb111111-queued"), ("taken", "bf-fb222222-taken"), ("done", "bf-fb333333-done"), ("queue-parked", "bf-fb444444-parked")):
        (tmp_path / dirname).mkdir()
        (tmp_path / dirname / f"{stem}.md").write_text("brief")
    status = tmp_path / "STATUS.tsv"
    status.write_text("00:00Z\tany\tbf-fb555555-status\tok\n")
    env = types.SimpleNamespace(
        read=lambda p, default="": pathlib.Path(p).read_text() if pathlib.Path(p).exists() else default,
        status_file=lambda root: pathlib.Path(root) / "STATUS.tsv",
    )
    assert feedback.fb_stems(tmp_path, env=env) == {
        "bf-fb111111-queued", "bf-fb222222-taken", "bf-fb333333-done", "bf-fb444444-parked", "bf-fb555555-status"
    }


def test_guard_duty_asks_once_per_day_and_quarantines_repeated_failures():
    def boom(st):
        raise ValueError("bad")

    asks, flags, logged = [], [], []
    env = types.SimpleNamespace(
        _mtimes=lambda files: {str(f): 0 for f in files},
        NEVER_QUARANTINE=set(),
        ask_row=lambda st, duty, err: asks.append((duty, str(err))),
        flag=lambda st, text: flags.append(text),
        log_line=lambda duty, text: logged.append(text),
        reload_touched=lambda err: None,
    )
    st = {}
    lines = [op.guard_duty(st, boom, "2026-12-24", env=env) for _ in range(3)]

    assert all(line and line.startswith("ERROR ValueError: bad") for line in lines)
    assert asks == [("boom", "bad")] and len(flags) == 3
    assert logged == ["quarantined boom"] and "boom" in st["quarantine"]
    assert op.guard_duty(st, boom, "2026-12-24", env=env) is None

def test_guard_quarantine_traces_addon_frames_so_an_addon_fix_lifts_it():
    def duty(st):
        return op.write_pulse(env=types.SimpleNamespace())

    env = types.SimpleNamespace(
        _mtimes=lambda files: {str(f): 0 for f in files},
        NEVER_QUARANTINE=set(),
        ask_row=lambda *a: None,
        flag=lambda *a: None,
        log_line=lambda *a: None,
        reload_touched=lambda err: None,
    )
    st = {}
    for _ in range(3):
        op.guard_duty(st, duty, "2026-12-24", env=env)
    assert any(str(pathlib.Path(op.__file__).resolve()) == f for f in st["quarantine"]["duty"])


def test_an_empty_paid_balance_stops_the_lane_before_any_spend_but_never_a_plan_lane(tmp_path):
    env = types.SimpleNamespace(
        _usd=lambda v, d: d if v is None else float(v),
        balance_usd=lambda root, gw, max_age_s=None: 0.9,
        is_paid=lambda lane, L, spent: L["billing"] == "payg",
    )
    env.under_floor = lambda L, lane, root: op.under_floor(L, lane, root, env=env)
    lanes = {"pp": {"billing": "payg", "floor_usd": 1}, "plan": {"billing": "plan", "floor_usd": 1}}
    assert list(op.paid_stops(lanes, {}, {"daily_usd": 10}, tmp_path, env=env)) == ["pp"]


def test_supply_lanes_picks_paid_plans_under_half_month_and_idle_lanes_with_room(tmp_path):
    from swarm.core import supply as Q
    R = {"lanes": {
        "under": {"billing": "plan", "cap": 2},
        "over": {"billing": "plan", "cap": 2},
        "payg": {"billing": "payg", "cap": 2},
        "noread": {"billing": "plan", "cap": 2},
        "offline": {"billing": "free", "cap": 0},
    }}
    quotas = {
        "under": {"held": False, "windows": [{"kind": "monthly", "used_pct": 20.0}, {"kind": "5h", "used_pct": 10.0}]},
        "over": {"held": False, "windows": [{"kind": "monthly", "used_pct": 60.0}]},
        "payg": {"held": False, "windows": []},
        "noread": {"held": False, "windows": [{"kind": "monthly", "used_pct": None}, {"kind": "5h", "used_pct": 10.0}]},
        "offline": {"held": False, "windows": []},
    }
    env = types.SimpleNamespace(
        sw=types.SimpleNamespace(status_rows=lambda h: []),
        pool_held=lambda cfg, ln, rows, now: False,
        routing=types.SimpleNamespace(lane_quota=lambda cfg, ln, root, now: quotas[ln]),
        ROOT=tmp_path,
    )
    assert Q.supply_lanes(R, 1_700_000_000.0, env=env) == ["under", "over", "payg"]


def test_reboot_is_log_only_unless_apt_reboot_is_true(tmp_path, monkeypatch):
    monkeypatch.setattr(pathlib.Path, "exists", lambda self: str(self) == "/var/run/reboot-required")
    monkeypatch.setattr(op.config, "role", lambda key: "launcher" if key == "launcher" else "")
    calls = []
    conf = {"ops": {}}
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        DRY=False,
        read=lambda p: "linux-image\n",
        log_line=lambda *a: None,
        post=lambda *a, **k: None,
        put=lambda *a, **k: None,
        run=lambda *a, **k: calls.append(a) or (0, ""),
        sw=types.SimpleNamespace(load=lambda: conf),
    )
    night = 1_797_818_400   # 2026-12-21 02:00Z
    assert op.reboot({"reboot_announced": night - 86400}, [], now=night, env=env) == "; reboot pending, log-only"
    assert not calls
    conf["ops"] = {"apt_reboot": True}
    st = {}
    assert op.reboot(st, [], now=night - 86400, env=env) == "; reboot pending, announced"
    assert not calls, "announced a day ahead first"
    op.reboot(st, [], now=night, env=env)
    assert [a[:4] for a in calls] == [("sudo", "-n", "systemctl", "reboot")]


def test_requeue_never_brings_back_a_dropped_job(tmp_path):
    from swarm.core import queue as core_queue
    for d in ("queue", "taken", "done"):
        (tmp_path / d).mkdir()
    for jid in ("obsolete-fix", "transient-fix"):
        (tmp_path / "done" / f"{jid}.md").write_text("lane: free\nTask\n")
    rows = [
        ["00:01Z", "free", "obsolete-fix", "fail rc=1"],
        ["00:06Z", "-", "obsolete-fix", "dropped", "superseded"],
        ["00:07Z", "free", "transient-fix", "fail rc=1"],
    ]
    def _requeue_once(task, why, lane_hint="any", root=None, on_stuck=None):
        (pathlib.Path(root) / "queue" / f"{task['id']}-retry.md").write_text(why)
        return True
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        DRY=False,
        sw=types.SimpleNamespace(load=lambda: {"lanes": {}}, status_rows=lambda hours: iter(rows)),
        swarm_run=types.SimpleNamespace(requeue_once=_requeue_once),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        _has_successor=lambda jid: False,
        covered=lambda jid: False,
        _stuck_line=lambda *a: None,
        _row_age_h=lambda r, now: None,
    )
    assert core_queue.requeue({}, env=env) == "transient-fix-retry"
    assert not (tmp_path / "queue" / "obsolete-fix-retry.md").exists()


@pytest.mark.parametrize("others,stuck,retried", [
    ({}, "", False),                                      # the only lane tried it: a retry could never start
    ({"two": {}}, "- 01-01 00:08Z `bad-fix` (w) 1 attempts\n", False),   # already parked
    ({"two": {}}, "", True),                              # a lane has not tried it yet, listed in kinds.build or not
    ({"two": {"only": "rv"}}, "", False),                 # reviews only
    ({"two": {"pinned_only": True}}, "", False),          # takes no lane:any brief
])
def test_requeue_skips_a_retry_no_lane_would_take(tmp_path, others, stuck, retried):
    from swarm.core import config, queue as core_queue
    for d in ("queue", "taken", "done"):
        (tmp_path / d).mkdir()
    (tmp_path / "done" / "bad-fix.md").write_text("lane: any\nTask\n")
    (tmp_path / "STUCK.md").write_text(stuck)
    asked, parked = [], []
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, routing=config,
        sw=types.SimpleNamespace(load=lambda: {"lanes": {"one": {}, **others}, "kinds": {"build": ["one"]}}, status_rows=lambda hours: iter([["00:07Z", "one", "bad-fix", "fail rc=1"]])),
        swarm_run=types.SimpleNamespace(requeue_once=lambda task, *a, **k: asked.append(task["id"]) or True),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        _has_successor=lambda jid: False, covered=lambda jid: False,
        _stuck_line=lambda jid, lane, why: parked.append(jid), _row_age_h=lambda r, now: None,
    )
    core_queue.requeue({}, env=env)
    assert asked == (["bad-fix"] if retried else [])
    assert parked == ([] if retried or stuck else ["bad-fix"])


def test_auto_fix_briefs_are_only_for_swarm_faults_and_at_most_three(tmp_path):
    import sqlite3
    import time
    for d in ("queue", "taken", "done", "out"):
        (tmp_path / d).mkdir()
    db_path = tmp_path / "telemetry.db"
    rows = [("rate_limit_429", "provider")] * 4 + [("empty_task", "brief")] * 4 + [(f"cause{i}", "swarm") for i in range(4) for _ in range(3)]
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head)")
    for i, (cause, blame) in enumerate(rows):
        ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(1_700_000_000 - i))
        con.execute("INSERT INTO failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (f"j{i}", "fw", "m", ts, cause, "d", f"ex{i}", "x", "r", 10, "build", "work", 0, 1, None, blame, ""))
    con.commit(); con.close()
    added = []
    fix_class = {"brief": "educate-agent", "swarm": "fix-swarm", "provider": "provider-ask", "host": "fix-swarm", "lane": "fix-swarm"}
    tm = types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db_path), FIX_CLASS=fix_class)
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        DRY=False,
        FIXF_MAX_NEW=3,
        _auto_brief_off=lambda kind: False,
        tele=lambda: tm,
        telemetry_file=lambda root: db_path,
        insight_since=lambda now, hours: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now - hours * 3600)),
        routing=types.SimpleNamespace(noop_expected=lambda bid: False),
        insight=lambda *a: None,
        _fixf_open=lambda cause: False,
        _fixf_recent=lambda cause, now: False,
        _fixf_item_id=lambda cause, now: feedback._fixf_item_id(cause, now, env=env),
        _duplicate_reason=lambda item_id, root: None,
        _fixf_brief=lambda cause, d, pri=8, prior=None: f"cwd: {tmp_path}\nlane: any\nfix {cause}\n",
        add_brief=lambda bid, text: added.append(bid) or True,
    )
    env._fixf_iso = lambda now, hours: feedback._fixf_iso(now, hours, env=env)
    env._fixf_groups = lambda t, now: feedback._fixf_groups(t, now, env=env)
    feedback.failure_fixes({}, now=1_700_000_000, env=env)
    assert len(added) == 3 and all(b.startswith("fixf-cause") for b in added), added


def test_a_dead_tick_pages_the_operator(tmp_path):
    import os
    from swarm.core import state as core_state
    pages = []
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        notify_once=lambda st, key, text, now=None: pages.append(text) or True,
    )
    (tmp_path / "ops_state.json").write_text("{}")
    os.utime(tmp_path / "ops_state.json", (1000, 1000))
    assert core_state.heartbeat({}, now=1000 + 60 * 60, env=env) == "" and not pages
    assert core_state.heartbeat({}, now=1000 + 100 * 60, env=env).startswith("notified") and len(pages) == 1


def test_loop_due_and_model_loop_backoff_and_upgrades_hold(tmp_path):
    from swarm.core import queue as core_queue
    st = {}
    t0 = 1_700_000_000.0
    assert core_queue.loop_due(st, "model:hunt", "empty", now=t0) == t0 + 6 * 3600
    assert core_queue.loop_due(st, "model:hunt", "pending", now=t0 + 60) == float("inf")
    assert core_queue.loop_due(st, "model:hunt", "find", now=t0 + 120, detail="b1") == t0 + 120 + 3 * 3600

    ran = []
    qenv = types.SimpleNamespace(
        ROOT=tmp_path, _queued=[], log_line=lambda *a: None,
        loop_key=core_queue.loop_key, loop_due=core_queue.loop_due,
        loop_outcome=lambda s, ids, now=None: (None, None),
    )
    (tmp_path / "queue").mkdir(); (tmp_path / "taken").mkdir()
    assert core_queue.model_loop(st, "fill", lambda: ran.append(1) or "ok", now=t0, env=qenv) == "ok" and ran == [1]

    uenv = types.SimpleNamespace(
        CRSS="crss", DRY=True, paused=lambda: True, reboot=lambda s, ss: "",
        apt_security=lambda: "0 security", run=lambda *a: (0, "[]"), sw=_sw(ops={"session_restart": True}),
    )
    assert "paused (NO_NUDGE)" in op.upgrades({}, env=uenv)


def test_host_upkeep_runs_only_what_is_switched_on():
    """Nothing on the host changes, and no command runs, until an ops setting asks for it; the pause flag does not turn updates on."""
    ran = []
    env = types.SimpleNamespace(CRSS="sessions", DRY=True, paused=lambda: True, reboot=lambda st, s: "; reboot looked at", deps_brief=lambda st: "none due",
                                apt_security=lambda: ran.append("apt") or "apt done", run=lambda *a: ran.append(a) or (1, "no such tool"), sw=_sw())
    assert op.upgrades({}, env=env) == "" and not ran
    env.sw = _sw(ops={"apt_upgrade": True})
    assert "apt done" in op.upgrades({}, env=env) and ran == ["apt"], "updates need no session tool"
    ran.clear(); env.sw = _sw(ops={"apt_upgrade": True, "apt_reboot": True})
    assert "reboot looked at" not in op.upgrades({}, env=env), "no reboot while the busy sessions are unknown"
    ran.clear(); env.sw = _sw(ops={"apt_upgrade": True, "session_restart": True})
    assert op.upgrades({}, env=env) == "session list unreadable; restarted nothing" and "apt" not in ran


def test_the_digest_alert_goes_through_the_configured_command(tmp_path):
    ran, now = [], dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.timezone.utc)
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, loop_line=lambda st: "", write_daily_digest=lambda n: None, flag=lambda *a: None,
                                run=lambda *a: ran.append(a) or (0, ""), sw=_sw(ops={"digest_hour": 9}))
    assert op.digest({"needs": ["sign in"]}, now=now, env=env) == "wrote digest; no operator alert" and not ran
    env.sw = _sw(ops={"digest_hour": 9}, site={"notify_cmd": ["tell", "-s", "{subject}", "{text}"]})
    assert "sent 1" in op.digest({"needs": ["sign in"]}, now=now, env=env)
    assert ran == [("tell", "-s", "swarm digest", "Needs you (1): sign in")]


def test_drops_audit_is_silent_when_clean_and_reports_lost_or_silently_failed_work(tmp_path, monkeypatch):
    posted, rows = [], []
    monkeypatch.setattr(op.config, "role", lambda key: "launcher")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, drops_audit=types.SimpleNamespace(scan=lambda root, days: list(rows)),
        post=lambda st, to, text, key=None: posted.append((to, text, key)) or True,
    )
    st, t0 = {}, 2_000_000_000.0
    assert op.drops_duty(st, now=t0, env=env) == "drops audit clean" and not posted and st["drops_audit_at"] == t0
    assert op.drops_duty(st, now=t0 + 3600, env=env) == "" and not posted
    rows[:] = [{"brief": "lost-brief", "class": "fail", "disposition": "needs-requeue"},
               {"brief": "silent-fail", "class": "stopped", "disposition": "needs-requeue"}]
    assert op.drops_duty(st, now=t0 + 25 * 3600, env=env) == "posted drops audit (2 needs-requeue)"
    assert posted and posted[0][0] == "launcher" and "lost-brief" in posted[0][1] and "silent-fail" in posted[0][1] and "2 needs-requeue" in posted[0][1], posted


def test_feedback_queues_valid_draft_and_marks_new_row_drafting(tmp_path):
    import os, time
    drafts = tmp_path / "drafts"; drafts.mkdir()
    df = drafts / "fb-a1b2c3.md"
    df.write_text(f"cwd: {tmp_path}\nlane: any\nFix bug.\n")
    os.utime(df, (time.time() - 300,) * 2)
    marked, added = [], []
    row = ["dead01", "2026-12-24", "alice", "bug", "new", "", "", "2", "broken thing"]
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, DRAFTS=drafts, QUALITY="", GATED=feedback.re.compile(r"$^"),
        fb=types.SimpleNamespace(read_rows=lambda r: []),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        status_file=lambda r: r / "STATUS.tsv", landed_file=lambda r: r / "landed.txt",
        fb_brief_keys=lambda r: {},
        swarm=lambda *a: (0, ""), fb_pick_rows=lambda r, b: [row], draft_slot=lambda: False,
        fb_draft_text=lambda p: f"cwd: {tmp_path}\nlane: any\nDraft {p}\n",
        add_brief=lambda name, text: added.append(name) or True,
        fb_set=lambda r, k, **kw: marked.append((k, kw)),
        fb_landed=lambda r, k: (False, ""), fb_note=lambda *a: None,
    )
    feedback.feedback({}, env=env)
    assert list((tmp_path / "queue").glob("bf-fba1b2c3-*.md"))
    assert added and marked == [("dead01", {"status": "drafting"})]


def test_fb_set_never_rewrites_a_closed_row_and_drafting_skips_swarm_ops_alarm_rows(tmp_path):
    import contextlib, os, time
    from swarm.addons import feedback as fb
    tsv = tmp_path / "FEEDBACK.tsv"
    tsv.write_text("ab12cd\t2026-12-23T00:00Z\tswarm-ops\tbug\tdropped\t\t\t1\tfoo swarm\tunder alarm threshold\n")
    env = types.SimpleNamespace(DRY=False, fb=types.SimpleNamespace(
        fb_lock=lambda r: contextlib.nullcontext(), read_rows=lambda r: fb.read_rows(r), write_rows=lambda r, rows: fb.write_rows(r, rows)))
    fb.fb_set(tmp_path, "ab12cd", status="human", reason="reopen", env=env)
    row = fb.read_rows(tmp_path)[0]
    assert row[4] == "dropped" and row[9] == "under alarm threshold"
    drafts = tmp_path / "drafts"; drafts.mkdir()
    (drafts / "rows-draft-rows-fb-x1.md").write_text("ab12cd: alarm\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "draft-rows-fb-x1.deepseek.log").write_text("")
    marked = []
    env2 = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, DRAFTS=drafts, QUALITY="", GATED=fb.re.compile(r"$^"),
        fb=types.SimpleNamespace(read_rows=lambda r: [["ab12cd", time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), "swarm-ops", "bug", "new", "", "", "1", "foo swarm"]], TERMINAL=fb.TERMINAL, age_days=fb.age_days),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        status_file=lambda r: r / "STATUS.tsv", landed_file=lambda r: r / "landed.txt",
        fb_brief_keys=lambda r: {}, swarm=lambda *a: (0, ""), fb_pick_rows=lambda r, b: [],
        draft_slot=lambda: False, fb_draft_text=lambda p: "", add_brief=lambda name, text: True,
        fb_set=lambda r, k, **kw: marked.append((k, kw)),
        fb_landed=lambda r, k: (False, ""), fb_note=lambda *a: None,
    )
    fb.feedback({}, env=env2)
    assert not [m for m in marked if m[0] == "ab12cd" and m[1].get("status") == "human"]


def test_watch_alerts_on_401_credits_stopped_service_and_dedupes(tmp_path, configure):
    from swarm.core import state as core_state
    configure({"ops.units": ["swarm.service"]})
    (tmp_path / "queue").mkdir()
    sent = []
    rows = [
        ["00:01Z", "fw", "j1", "fail rc=1", "HTTP 401 unauthorized"],
        ["00:02Z", "zen", "j2", "fail rc=1", "HTTP 402 insufficient credit"],
    ]
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        sw=types.SimpleNamespace(status_rows=lambda h: rows),
        run=lambda *a: (3, "inactive"), paused=lambda: False,
        jload=lambda p, d: d,
        notify_once=lambda st, k, text: (k not in st.setdefault("sent", set())) and (st["sent"].add(k) or sent.append(k) or True),
    )
    env.watch_causes = lambda st: core_state.watch_causes(st, now=1_700_000_000, env=env)
    st = {}
    out = core_state.watch(st, env=env)
    assert {"key401:fw", "credits:zen", "unit:swarm.service"} <= set(sent) and "notified:" in out
    assert core_state.watch(st, env=env) == ""


def test_watch_credits_ignores_402_in_job_id_and_patch_path(tmp_path):
    from swarm.core import state as core_state
    (tmp_path / "queue").mkdir()
    rows = [
        ["00:43Z", "vercel", "res-fx-fail-402-stop-1226", "ok", "commits=1 sha=4a3a61d patch=/tmp/x/out/res-fx-fail-402-stop-1226.patch", "402s", "res-fx-fail-402-stop-1226.vercel.log"],
        ["00:43Z", "vercel", "res-prose-1226", "ok", "fixes the 402 live-probe bypass", "402s", "res-prose-1226.vercel.log"],
        ["00:43Z", "prime", "j8", "fail rc=1", "box-tokens in=9993 out=546 reason=402"],
        ["00:44Z", "zen", "j9", "fail rc=1", "HTTP 402 insufficient credit"],
    ]
    env = types.SimpleNamespace(ROOT=tmp_path, sw=types.SimpleNamespace(status_rows=lambda h: rows), run=lambda *a: (0, "active"), jload=lambda p, d: d)
    out = core_state.watch_causes({}, now=1_700_000_000, env=env)
    assert {k for k in out if k.startswith("credits:")} == {"credits:zen"} and out["credits:zen"].startswith("swarm: zen credits depleted")


def test_watch_401_ignores_review_prose_and_dropped_rows(tmp_path):
    from swarm.core import state as core_state
    (tmp_path / "queue").mkdir()
    rows = [
        ["00:01Z", "vercel", "rv-xb-cf2-models-again", "reviewed", "land - after removing the unauthorized morning hook, tests pass."],
        ["00:02Z", "-", "j2", "dropped", "superseded-by:fx-key-401-1226"],
        ["00:03Z", "fw", "j3", "fail rc=1", "HTTP 401 unauthorized"],
    ]
    env = types.SimpleNamespace(ROOT=tmp_path, sw=types.SimpleNamespace(status_rows=lambda h: rows), run=lambda *a: (0, "active"), jload=lambda p, d: d)
    out = core_state.watch_causes({}, now=1_700_000_000, env=env)
    assert {k for k in out if k.startswith("key401:")} == {"key401:fw"}

def test_failure_alarm_closes_a_preexisting_row_under_threshold(tmp_path):
    import types
    from swarm.addons import feedback
    (tmp_path / "FAILURES.tsv").write_text("cause\tn\ncrash\t5\n")
    feedback.fb_file("crash swarm", "bug", "swarm-ops", root=tmp_path)
    feedback.fb_file("real note", "bug", "swarm-ops", root=tmp_path)
    class Gone:
        def failures_report(self, days=7, limit=15): return "cause\tblame\tcount\tlanes\tex\tfix_class\n"
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, fb=feedback,
        failure_fixes=lambda st, now: "",
        tele=lambda: Gone(),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        _common_causes_text=lambda now: "",
        post=lambda st, to, text: True,
    )
    feedback.failures_digest({}, now=1_700_000_000, env=env)
    rows = {r[8]: r for r in feedback.read_rows(tmp_path)}
    assert rows["crash swarm"][4] == "dropped" and "under alarm threshold" in rows["crash swarm"][9], rows
    assert rows["real note"][4] == "new", rows


def test_failures_digest_and_fails_view_surface_recent_failures(tmp_path, capsys, monkeypatch):
    import sqlite3
    from swarm.addons import views, feedback
    monkeypatch.setattr(feedback.config, "role", lambda key: "launcher" if key == "launcher" else "")
    (tmp_path / "FAILURES.tsv").write_text("cause\tn\nprovider_err\t5\n")
    posted = []
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False,
        failure_fixes=lambda st, now: "",
        tele=lambda: types.SimpleNamespace(failures_report=lambda **kw: ""),
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        _common_causes_text=lambda now: "",
        post=lambda st, to, text: posted.append((to, text)) or True,
    )
    st = {}
    feedback.failures_digest(st, now=1_700_000_000, env=env)
    feedback.failures_digest(st, now=1_700_000_100, env=env)
    assert len(posted) == 1 and "provider_err" in posted[0][1]

    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE failures (ts, lane, job, submitter, cause, blame, detail, brief_head)")
    con.execute("INSERT INTO failures VALUES ('2026-12-24T00:00Z','fw','j1','alice','timeout','lane','slow','head1')")
    con.execute("INSERT INTO failures VALUES ('2026-12-24T00:01Z','fw','j2','bob','other','swarm','err','head2')")
    con.commit(); con.close()
    def _query(sql, args=()):
        c = sqlite3.connect(db)
        try:
            cur = c.execute(sql, args)
            return [d[0] for d in cur.description], cur.fetchall()
        finally:
            c.close()

    tm = types.SimpleNamespace(ROOT=tmp_path, query=_query)
    views.fails_view(tm, tmp_path, "alice", "timeout", 10)
    out = capsys.readouterr().out
    assert "j1" in out and "j2" not in out


def test_an_empty_site_block_skips_every_installation_reader(tmp_path, monkeypatch):
    from swarm.addons import tokens
    from swarm.core import config, gates
    p = tmp_path / "routing.json"
    p.write_text('{"site": {}}')
    monkeypatch.setattr(config, "PATH", p)
    monkeypatch.setattr(gates, "_run", types.SimpleNamespace(routing=config), raising=False)
    assert list(op.repeats(env=None)) == [] and config.site_path("dup_lint") is None and config.site_path("weekly_limit") is None
    assert tokens.owner_of("-home-u-x") == "home-u-x"
    assert gates.search_hygiene().endswith("use `command -v NAME` for tools.")
    assert op.restartable([{"name": "a", "status": "idle", "version": "1", "sid": "a"}], "2", "^$", "", lambda s: False, lambda s: 3600)


def test_fb_landed_requires_the_branch_to_be_an_ancestor_of_main(tmp_path):
    (tmp_path / "done").mkdir()
    brief = tmp_path / "done" / "fb-job.md"
    brief.write_text("cwd: /repo\nlane: any\nwork\n")
    env = types.SimpleNamespace(
        read=lambda p: pathlib.Path(p).read_text(),
        sw=types.SimpleNamespace(header=lambda t: ({"cwd": "/repo"}, t)),
        lp=types.SimpleNamespace(lane_ref=lambda cwd, br: None),
        run=lambda *a: (0, ""),
        git=lambda cwd, *a: "abc123",
    )
    assert feedback.fb_landed(tmp_path, "fb-job", env=env) == (True, "abc123")
    env.run = lambda *a: (1, "")
    assert feedback.fb_landed(tmp_path, "fb-job", env=env) == (False, "")


def test_append_ask_gives_unique_ids_and_a_receipt_field(tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(op.config, "role", lambda key: "coord-a-1214" if key == "coordinator" else "")
    f = tmp_path / "ledger.md"
    f.write_text("| 41 | 01-01 00:00Z | old ask | desk-1214 | us | OPEN: see swarm/OPS_LOOP.log | | |\n")
    threads = [threading.Thread(target=op._append_ask, args=(f, "", f"duty failed {i}")) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in f.read_text().splitlines() if line.startswith("|")]
    ids = [r[0] for r in rows]
    assert len(ids) == len(set(ids)) == 9, ids
    assert all("RECEIPT owed" in r[-1] and r[-2] == "coord-a-1214" for r in rows[1:]), rows[1:]


def test_feedback_human_row_posts_one_coordinator_message_and_no_operator_row(tmp_path, monkeypatch):
    import time
    from swarm.core import config as cfgmod
    drafts = tmp_path / "drafts"; drafts.mkdir()
    posted, todos = [], []
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    fb = tmp_path / "FEEDBACK.tsv"
    fb.write_text("\t".join(["ab12cd", ts, "alice", "bug", "human", "", "", "1", "needs a person", "", ""]) + "\n"
                  + "\t".join(["ef3456", ts, "bob", "bug", "drafting", "", "", "1", "row two text", "", ""]) + "\n")
    (tmp_path / "STATUS.tsv").write_text("00:00Z\tduty\tdraft-rows-fb-test\tok\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "draft-rows-fb-test.other-lane.log").write_text("human: ef3456 needs person\n")
    (drafts / "rows-draft-rows-fb-test.md").write_text("ef3456: x\n")
    monkeypatch.setattr(cfgmod, "role", lambda key: "coord-a" if key == "coordinator" else "")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, DRAFTS=drafts, QUALITY="", GATED=feedback.re.compile(r"$^"),
        fb=feedback,
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        status_file=lambda r: r / "STATUS.tsv", landed_file=lambda r: r / "landed.txt",
        fb_brief_keys=lambda r: {},
        swarm=lambda *a: (0, ""), fb_pick_rows=lambda r, b: [], draft_slot=lambda: False,
        fb_draft_text=lambda p: "", add_brief=lambda name, text: True,
        fb_set=lambda r, k, **kw: None, fb_landed=lambda r, k: (False, ""), fb_note=lambda *a: None,
        todo=lambda key, text=None: todos.append((key, text)) or "added",
        recipient=types.SimpleNamespace(post_bus=lambda summary, key, **kw: posted.append((summary, key, kw)) or True),
        said_done=lambda tid: False, flag=lambda st, text: None,
    )
    feedback.feedback({}, env=env)
    assert len(posted) == 2, posted
    by_key = {}
    for summary, key, kw in posted:
        assert kw.get("to") == "coord-a" and kw.get("sender") == "swarm-feedback", posted
        by_key.setdefault(key, []).append(summary)
    assert set(by_key) == {"fb-human-ab12cd", "fb-human-ef3456"}, posted
    assert "needs a person" in by_key["fb-human-ab12cd"][0] and "ab12cd" in by_key["fb-human-ab12cd"][0]
    assert "needs person" in by_key["fb-human-ef3456"][0] and "ef3456" in by_key["fb-human-ef3456"][0]
    assert len(by_key["fb-human-ef3456"]) == 1, posted
    assert not todos and not list(tmp_path.glob("*TODO*"))
    feedback.feedback({}, env=env)
    assert [p[1] for p in posted[2:]] == ["fb-human-ab12cd", "fb-human-ef3456"], posted


def test_failure_fix_is_judged_by_the_24h_failure_count_falling(tmp_path):
    import types
    from swarm.addons import feedback
    for d in ("queue", "taken", "done", "out"):
        (tmp_path / d).mkdir()
    now = 1_700_000_000
    fix = {"crash": {"count": 4, "lanes": {"fw": 4}, "examples": []}}
    added, stuck = [], []
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, FIXF_MAX_NEW=3,
        _auto_brief_off=lambda kind: False,
        tele=lambda: types.SimpleNamespace(),
        _fixf_groups=lambda tm, n: (fix, {}),
        _fixf_landed=lambda i: True,
        _fixf_open=lambda cause: False,
        _fixf_recent=lambda cause, n: False,
        _fixf_item_id=lambda cause, n: feedback._fixf_item_id(cause, n, env=env),
        _duplicate_reason=lambda item_id, root: None,
        _fixf_brief=lambda cause, d, pri=8, prior=None: f"fix {cause} pri {pri} prior={prior}",
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        _stuck_line=lambda *a: stuck.append(a),
        insight=lambda *a: None,
    )
    env._fixf_iso = lambda n, h: feedback._fixf_iso(n, h, env=env)

    # landed fix, count fell from 10 to 4 (<= half): marked fixed, no new brief
    st = {"fixf": {"crash": {"id": "fixf-crash-20260101", "queued_at": now - 100000, "baseline": 10,
                             "state": "open", "pri": 8}}}
    out = feedback.failure_fixes(st, now=now, env=env)
    assert st["fixf"]["crash"]["state"] == "fixed" and st["fixf"]["crash"]["low"] == 4, st
    assert "fixf fixed crash (4/10)" in out and not added, (out, added)

    # fixed and the count climbs off its low (4 -> 9): one pri 9 recur brief, baseline becomes the new count
    fix["crash"]["count"] = 9
    out = feedback.failure_fixes(st, now=now + 10, env=env)
    assert len(added) == 1 and added[0][0].startswith("fixf-crash-") and "pri 9" in added[0][1], added
    assert st["fixf"]["crash"]["state"] == "recurred" and st["fixf"]["crash"]["baseline"] == 9, st
    assert stuck and "cause crash is back: 24h count 9 (was 10" in stuck[0][2], stuck


def test_health_restarts_stopped_units_and_flags_the_one_that_will_not_start(tmp_path, configure):
    from swarm.core import state as core_state
    (tmp_path / "queue").mkdir()
    (tmp_path / "LAND_READY.tsv").write_text("")
    (tmp_path / "METERS.md").write_text("")
    (tmp_path / "provider_costs.tsv").write_text("")
    units = ["swarm.service", "swarm-tick.timer", "costbench.timer"]
    configure({"ops.units": units})
    state = {u: "inactive" for u in units}
    started, flags = [], []

    def run(*a):
        if a[:3] == ("systemctl", "--user", "is-active"):
            u = a[3]
            return (0 if state.get(u) == "active" else 3, state.get(u, "inactive"))
        if a[:3] == ("systemctl", "--user", "start"):
            u = a[3]; started.append(u)
            if u != "costbench.timer": state[u] = "active"
            return (0, "")
        return (0, "")

    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, HOME=tmp_path,
        paused=lambda: False, run=run,
        flag=lambda st, text, key=None: flags.append(text),
        land_ready_file=lambda root: tmp_path / "LAND_READY.tsv",
        swarm=lambda *a: None,
        sw=types.SimpleNamespace(status_rows=lambda *a: [], load=lambda: {"tick": {}, "lanes": {}}),
        read=lambda p: "",
        runway_flags=lambda st, text: None,
        invariants=lambda: {}, land_table=lambda: (0, 0, 0), land_rate_line=lambda land: "",
    )
    core_state.health({}, env=env)
    assert "swarm.service" in started and "costbench.timer" in started
    assert any("costbench.timer" in f and "would not start" in f for f in flags)


def test_watch_causes_alert_on_full_disk_and_low_success(tmp_path, monkeypatch):
    from swarm.core import state as core_state
    (tmp_path / "queue").mkdir()
    rows = [["t", "fw", f"j{i}", "fail rc=1", "x"] for i in range(10)]
    env = types.SimpleNamespace(
        ROOT=tmp_path, sw=types.SimpleNamespace(status_rows=lambda *a: rows),
        run=lambda *a: (0, "active"), jload=lambda p, d: d, paused=lambda: False,
    )
    monkeypatch.setattr(core_state.shutil, "disk_usage", lambda p: types.SimpleNamespace(used=91, total=100))
    st = {"queue_seen": 0}
    out = core_state.watch_causes(st, now=1_700_000_000, env=env)
    assert "disk" in out and "low_ok" not in out
    assert "low_ok" in core_state.watch_causes(st, now=1_700_000_000 + 2 * 3600, env=env)


def test_watch_alerts_when_the_health_owner_timer_or_session_is_gone(tmp_path, monkeypatch, configure):
    from swarm.core import state as core_state
    configure({"ops.units": ["swarm.service", "wake.timer"], "ops.watch_sessions": ["desk"], "site.session_cli": "/usr/bin/crss"})
    (tmp_path / "queue").mkdir()
    monkeypatch.setattr(core_state.shutil, "disk_usage", lambda p: types.SimpleNamespace(used=1, total=100))

    def env_for(timer, sessions, crss="/usr/bin/crss"):
        def run(*a):
            if a[:3] == ("systemctl", "--user", "is-active"):
                return (0, timer) if a[3] == "wake.timer" else (0, "active")
            if a and a[0] == crss:
                return (0, json.dumps([{"name": s} for s in sessions]))
            return (0, "")
        return types.SimpleNamespace(ROOT=tmp_path, CRSS=crss, paused=lambda: False, sw=types.SimpleNamespace(status_rows=lambda *a: []), run=run, jload=lambda p, d: d)

    out = core_state.watch_causes({}, now=1_700_000_000, env=env_for("inactive", ["desk"]))
    assert "unit:wake.timer" in out and "session:desk" not in out
    out = core_state.watch_causes({}, now=1_700_000_000, env=env_for("active", ["other"]))
    assert "session:desk" in out and "unit:wake.timer" not in out
    out = core_state.watch_causes({}, now=1_700_000_000, env=env_for("active", ["desk"]))
    assert "unit:wake.timer" not in out and "session:desk" not in out



def test_sync_docs_rewrites_lane_lines_from_the_routing_file(tmp_path, monkeypatch):
    from swarm.core import state as core_state, config as core_config
    from swarm.addons import reports
    from conftest import lane, write_routing
    routing = write_routing(tmp_path / "routing.json", {"alpha": lane(cap=2), "beta": lane(tool="codex", privacy="public", cap=1)})
    monkeypatch.setenv("SWARM_ROUTING", str(routing))
    doc = tmp_path / "CLAUDE.md"
    doc.write_text("head\n<!-- routing:begin -->\nSTALE\n<!-- routing:end -->\ntail\n")
    monkeypatch.setattr(core_state._config, "site", lambda key: [str(doc)] if key == "routing_docs" else None)
    env = types.SimpleNamespace(
        HOME=tmp_path, DRY=False,
        read=lambda p: pathlib.Path(p).read_text(),
        routing=types.SimpleNamespace(PATH=routing, load=core_config.load),
        reports=reports, flag=lambda st, t: None,
    )
    st = {}
    core_state.sync_docs(st, env=env)
    body = doc.read_text()
    assert "STALE" not in body and "alpha(2)" in body and "beta(1)" in body
    assert st["routing"] == routing.stat().st_mtime

def test_self_improve_retries_an_unlanded_check_after_seven_days(monkeypatch, tmp_path):
    monkeypatch.setattr(op.config, "role", lambda key: "operator" if key == "coordinator" else "")
    monkeypatch.setattr(op.config, "site_path", lambda key: None)
    queued = {}
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        _auto_brief_off=lambda kind: False,
        repeats=lambda: [("7", "the operator keeps repeating this rule", "RECURRED after its fix", "-")],
        read=lambda p, default="": default,
        landed_file=lambda root: tmp_path / "landed.txt",
        land_ready_file=lambda root: tmp_path / "land_ready.tsv",
        post=lambda *a: None,
        add_brief=lambda name, text: queued.setdefault(name, text) or True,
        QUALITY="QUALITY",
    )
    day = op.time.strftime("%F", op.time.gmtime())
    old = (op.datetime.date.fromisoformat(day) - op.datetime.timedelta(days=8)).isoformat()
    fresh = (op.datetime.date.fromisoformat(day) - op.datetime.timedelta(days=6)).isoformat()

    st = {"tried": {"7": old}}
    out = op._self_improve(st, env=env)
    assert queued and "queued" in out, out

    queued.clear(); st = {"tried": {"7": fresh}}
    out = op._self_improve(st, env=env)
    assert not queued and "no new check queued" in out, out

    st = {"tried": {"7": "landed"}}
    out = op._self_improve(st, env=env)
    assert not queued and "no new check queued" in out, out


def test_self_improve_queues_one_check_brief_for_a_recurred_rule(monkeypatch, tmp_path):
    monkeypatch.setattr(op.config, "role", lambda key: "operator" if key == "coordinator" else "")
    monkeypatch.setattr(op.config, "site_path", lambda key: None)
    queued = {}
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        _auto_brief_off=lambda kind: False,
        repeats=lambda: [("7", "the operator keeps repeating this rule", "RECURRED after its fix", "-")],
        read=lambda p, default="": default,
        landed_file=lambda root: tmp_path / "landed.txt",
        land_ready_file=lambda root: tmp_path / "land_ready.tsv",
        post=lambda *a: None,
        add_brief=lambda name, text: queued.setdefault(name, text) or True,
        QUALITY="QUALITY",
    )
    out = op._self_improve({}, env=env)
    assert len(queued) == 1, out
    (name, text), = queued.items()
    assert name.startswith("selfcheck-7-") and "queued" in out
    assert "Add exactly one row to DUE.tsv" in text and "the operator keeps repeating this rule" in text

def test_ops_loop_main_logs_a_receipt_for_each_duty(tmp_path, monkeypatch, configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "jload", lambda path, default=None: {})
    monkeypatch.setattr(ops_loop, "put", lambda *a: None)
    ran, receipts, clock = [], [], [0.0]
    def guard(st, duty, day=None):
        ran.append(duty.__name__)
        return f"receipt {duty.__name__}"
    monkeypatch.setitem(vars(ops_loop), "guard_duty", guard)
    monkeypatch.setattr(ops_loop, "log_line", lambda duty, text: receipts.append((duty, text)))
    ops_loop.main()
    assert len(ran) >= 30 and receipts == [(name, f"receipt {name}") for name in ran]


def test_the_tick_runs_only_the_queues_own_duties_until_addons_are_named(configure):
    from swarm import ops_loop
    names = lambda: {d.__name__ for d in ops_loop.duties()}
    configure({"ops.addons": [], "ops.duties_off": []})
    core = names()
    assert "health" in core and not core & {"self_improve", "digest", "credit_todo_clear", "upgrades", "feedback", "failures_digest"}
    configure({"ops.addons": ["feedback"], "ops.duties_off": ["health"]})
    assert "feedback" in names() and not names() & {"digest", "health"}

def test_standing_fill_runs_fill_when_queue_is_low_and_records_due_sweeps(tmp_path):
    from swarm.core import queue as Q
    root = tmp_path / "root"
    (root / "queue").mkdir(parents=True)
    calls = []
    fillmod = types.SimpleNamespace(KIND={"hunt": "x"}, skip_kinds=lambda R: set())

    def run(*argv, env=None):
        calls.append(argv)
        (root / "queue" / "hunt-repo-20251225.md").write_text("cwd: /w/repo\nlane: any\nx\n")
        return 0, "queued 1"

    sw = types.SimpleNamespace(
        load=lambda: {"tick": {"refill_below": 120}},
        offpeak_backlog=lambda R, holds, now: False,
        fill_bucket=lambda now: "r1",
    )
    env = types.SimpleNamespace(
        ROOT=root, DRY=False, sw=sw,
        queued_count=lambda supply=True: 3,
        jload=lambda p, d: d,
        fillmod=lambda: fillmod,
        sweep_repos=lambda R: ["repo"],
        loop_due=Q.loop_due, sweep_parts=Q.sweep_parts,
        run=run, tool=lambda name, r: name,
        _queued=[],
    )
    env._sweep_pending = lambda st, key, tid, now: Q._sweep_pending(st, key, tid, now, env=env)
    st = {}
    out = Q.standing_fill(st, env=env)
    assert out == "queued 1: hunt-repo-20251225", out
    assert calls and calls[0][1:] == ("fill", "r1")
    assert st["loops"][Q.sweep_key("hunt", "repo")]["pending"] == ["hunt-repo-20251225"]
    env.queued_count = lambda supply=True: 200
    assert Q.standing_fill(st, env=env) == "queue 200 full; gates refused: queue_full=1 | refused hunt:repo: queue_full"
    assert len(calls) == 1


def test_standing_fill_settles_a_finished_pending_sweep_before_refilling(tmp_path):
    """A stale pending sweep in the tune pass state must not leave the floor refill without candidates."""
    from swarm.core import queue as Q
    root = tmp_path / "root"
    (root / "queue").mkdir(parents=True)
    (root / "taken").mkdir()
    calls, status_calls = [], []
    fillmod = types.SimpleNamespace(KIND={"hunt": "x"}, skip_kinds=lambda R: set())

    def run(*argv, env=None):
        calls.append(argv)
        (root / "queue" / "hunt-repo-20260101.md").write_text("cwd: /w/repo\nlane: any\nx\n")
        return 0, "queued 1"

    rows = [["01-01 08:00Z", "omp", "hunt-repo-t010101", "ok", "no-change", "commits=0"],
            ["01-01 08:00Z", "omp", "sec-repo-t010101", "ok", "no-change", "commits=0"]]

    def status_rows(hours):
        status_calls.append(hours)
        return rows

    conf = {"tick": {"refill_below": 120}, "schedule": {"total": 4}, "lanes": {"lane": {"cap": 1}}}
    sw = types.SimpleNamespace(
        load=lambda: conf,
        offpeak_backlog=lambda R, holds, now: False,
        fill_bucket=lambda now: "r1",
        status_rows=status_rows,
    )
    env = types.SimpleNamespace(
        ROOT=root, DRY=False, sw=sw,
        queued_count=lambda supply=True: 3,
        jload=lambda p, d: d,
        fillmod=lambda: fillmod,
        sweep_repos=lambda R: ["repo"],
        loop_due=Q.loop_due, sweep_parts=Q.sweep_parts,
        run=run, tool=lambda name, r: name,
        read=lambda p, default="": default,
        landed_file=lambda r: r / "landed.txt",
        routing=types.SimpleNamespace(lane_quota=lambda *a, **k: {"held": False, "windows": []}),
        pool_held=lambda *a, **k: False,
        _queued=[],
    )
    env.loop_outcome = lambda s, ids, t, scan=None: Q.loop_outcome(s, ids, t, env=env, scan=scan)
    env._sweep_pending = lambda st, key, tid, now: Q._sweep_pending(st, key, tid, now, env=env)
    key = Q.sweep_key("hunt", "repo")
    sec_key = Q.sweep_key("sec", "repo")
    st = {"loops": {key: {"step": 0, "last": 0, "outcome": "pending", "pending": ["hunt-repo-t010101"]},
                    sec_key: {"step": 0, "last": 0, "outcome": "pending", "pending": ["sec-repo-t010101"]}}}
    out = Q.standing_fill(st, env=env)
    assert out == "queued 1: hunt-repo-20260101", out
    assert calls, "the finished pending sweep must be settled, not treated as a live source of work"
    assert st["loops"][key]["pending"] == ["hunt-repo-20260101"]
    assert st["loops"][sec_key]["outcome"] == "empty"
    assert status_calls.count(7 * 24) == 1, "one batch of pending sweeps shares one STATUS scan"


def test_feedback_closes_a_briefed_row_only_with_git_landing_evidence(tmp_path):
    import time
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    row = ["ab12cd", ts, "alice", "bug", "briefed", "bf-fbab12cd-010100", "", "1", "fix it", "", ""]
    (tmp_path / "FEEDBACK.tsv").write_text("\t".join(row) + "\n")
    (tmp_path / "landed.txt").write_text("lane/bf-fbab12cd-010100-swarm\n")
    setcalls, posts, drops = [], [], []
    landed = {"ok": False, "sha": "deadbeef"}
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, DRAFTS=drafts, QUALITY="", GATED=feedback.re.compile(r"$^"),
        fb=feedback,
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        status_file=lambda r: r / "STATUS.tsv",
        landed_file=lambda r: r / "landed.txt",
        fb_brief_keys=lambda r: {"ab12cd": "bf-fbab12cd-010100"},
        swarm=lambda *a: (0, ""), fb_pick_rows=lambda r, b: [], draft_slot=lambda: False,
        fb_draft_text=lambda p: "", add_brief=lambda name, text: True,
        fb_set=lambda r, k, **kw: setcalls.append((k, kw)),
        fb_landed=lambda r, k: (landed["ok"], landed["sha"] if landed["ok"] else ""),
        fb_watch_add=lambda r, k, to: None,
        fb_watch_drop=lambda r, k: drops.append(k),
        recipient=types.SimpleNamespace(resolve=lambda who, a, b: who, post_bus=lambda summary, key, **kw: posts.append((summary, key, kw)) or True),
        said_done=lambda tid: False, flag=lambda st, text: None,
        fb_note=lambda *a: None,
    )
    feedback.feedback({}, env=env)
    assert setcalls == [] and not posts and not drops, "a landed token without git proof must not close the row"
    landed["ok"] = True
    feedback.feedback({}, env=env)
    assert setcalls == [("ab12cd", {"status": "landed", "landed_ts": setcalls[0][1]["landed_ts"], "merge_sha": "deadbeef"})], setcalls
    assert drops == ["ab12cd"] and len(posts) == 1 and "deadbeef" in posts[0][0], (drops, posts)


def test_fill_py_queues_due_templates_into_a_low_queue(swarm_stack, tmp_path):
    import os
    import subprocess
    from conftest import lane
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": ["repo"], "extra_private": []})
    (tmp_path / "repo").mkdir()
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root),
           "SWARM_ROUTING": str(st.routing), "SWARM_SWEEP_DUE": "hunt:repo"}
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1", "hunt"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    q = list((st.root / "queue").glob("hunt-repo-*.md"))
    assert len(q) == 1 and f"cwd: {tmp_path / 'repo'}" in q[0].read_text(), (q, p.stdout, p.stderr)



def test_silent_lanes_file_one_owned_bug_row_and_close_when_the_lane_lands_or_votes(tmp_path):
    import sqlite3, time
    from swarm.addons import feedback
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, brief_type TEXT, ended TEXT, landed INTEGER DEFAULT 0, success INTEGER DEFAULT 0, fail_cause TEXT)")
    con.execute("CREATE TABLE lands (brief_id TEXT, job_row_id TEXT, ts TEXT)")
    now = 1_700_000_000
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    rows = [
        ("b1", "buildlane", "build", iso(now - 3600), 0, 0, None),
        ("b2", "buildlane", "build", iso(now - 1800), 0, 0, None),
        ("r0", "reviewlane", "review", iso(now - 7200), 0, 0, None),
        ("r1", "reviewlane", "review", iso(now - 3600), 0, 0, None),
        ("b0", "buildlane", "build", iso(now - 48 * 3600), 1, 0, None),
        ("rold", "reviewlane", "review", iso(now - 48 * 3600), 0, 1, None),
        ("o1", "offlane", "build", iso(now - 3600), 0, 0, None),
        ("h1", "heldlane", "build", iso(now - 3600), 0, 0, None),
        ("g1", "goodlane", "build", iso(now - 3600), 1, 0, None),
    ]
    for r in rows:
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", (r[0], r[0], r[1], r[2], r[3], r[4], r[5], r[6]))
    con.execute("INSERT INTO lands VALUES (?,?,?)", ("b0", "b0", iso(now - 48 * 3600)))
    con.commit()
    tm = types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db))
    pauses = {"holds": {"heldlane": now + 3600}}
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, fb=feedback,
        sw=types.SimpleNamespace(load=lambda: {"lanes": {"buildlane": {"cap": 1}, "reviewlane": {"cap": 1},
                                                         "offlane": {"cap": 0}, "heldlane": {"cap": 1}, "goodlane": {"cap": 1}}}),
        tele=lambda: tm, telemetry_file=lambda root: db,
        _fixf_iso=lambda n, h: iso(n - h * 3600),
        jload=lambda p, d: pauses,
        routing=types.SimpleNamespace(lane_held=lambda holds, lane, L, now=None: holds.get(lane, 0) > (now or time.time())),
    )
    st = {}
    feedback.lane_silent(st, now=now, env=env)
    rows = feedback.read_rows(tmp_path)
    open_rows = [r for r in rows if r[4] not in feedback.TERMINAL]
    titles = sorted(r[8] for r in open_rows)
    assert len(open_rows) == 2, open_rows
    assert titles == ["lane buildlane: build jobs finished with zero lands in 24h",
                      "lane reviewlane: review jobs with zero verdicts in 24h"], titles
    assert all(r[2] for r in open_rows), open_rows
    # no jobs in the window any more: the row stays open until the lane actually lands/votes again
    feedback.lane_silent(st, now=now + 25 * 3600, env=env)
    assert len([r for r in feedback.read_rows(tmp_path) if r[4] not in feedback.TERMINAL]) == 2
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", ("b3", "b3", "buildlane", "build", iso(now + 25 * 3600), 1, 0, None))
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", ("r2", "r2", "reviewlane", "review", iso(now + 25 * 3600), 0, 1, None))
    con.commit(); con.close()
    feedback.lane_silent(st, now=now + 25 * 3600 + 60, env=env)
    assert not [r for r in feedback.read_rows(tmp_path) if r[4] not in feedback.TERMINAL], feedback.read_rows(tmp_path)
    assert st.get("lane_silent") == {}, st


def _silent_env(tmp_path, jobs, lanes=None):
    import sqlite3, time, types
    from swarm.addons import feedback
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, brief_type TEXT, ended TEXT, landed INTEGER DEFAULT 0, success INTEGER DEFAULT 0, fail_cause TEXT)")
    con.execute("CREATE TABLE lands (brief_id TEXT, job_row_id TEXT, ts TEXT)")
    for r in jobs: con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", (r[0], r[0], *r[1:]))
    con.commit(); con.close()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    tm = types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db))
    return types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, fb=feedback,
        sw=types.SimpleNamespace(load=lambda: {"lanes": lanes or {"lane": {"cap": 1}}}),
        tele=lambda: tm, telemetry_file=lambda root: db,
        _fixf_iso=lambda n, h: iso(n - h * 3600),
        jload=lambda p, d: {},
        routing=types.SimpleNamespace(lane_held=lambda *a, **k: False),
    )


def test_silent_lane_with_one_finished_job_is_not_filed(tmp_path):
    from swarm.addons import feedback
    import time
    now = 1_700_000_000
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    env = _silent_env(tmp_path, [("b1", "lane", "build", iso(now - 3600), 0, 0, "quota"),
                                 ("r1", "lane", "review", iso(now - 3600), 0, 0, "quota")])
    st = {}
    assert feedback.lane_silent(st, now=now, env=env) == ""
    assert feedback.read_rows(tmp_path) == []


def test_build_alarm_is_cleared_only_by_a_landed_build_not_a_review(tmp_path):
    import sqlite3, time
    from swarm.addons import feedback
    now = 1_700_000_000
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    env = _silent_env(tmp_path, [("b1", "lane", "build", iso(now - 3600), 0, 0, "other"),
                                 ("b2", "lane", "build", iso(now - 1800), 0, 0, "other")])
    st = {}
    feedback.lane_silent(st, now=now, env=env)
    con = sqlite3.connect(env.telemetry_file(tmp_path))
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", ("rv1", "rv1", "lane", "review", iso(now + 60), 1, 1, None))
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", ("rv2", "rv2", "lane", "review", iso(now + 120), 0, 1, None))
    con.execute("INSERT INTO lands VALUES (?,?,?)", ("rv2", "rv2", iso(now + 120)))
    con.commit(); con.close()
    feedback.lane_silent(st, now=now + 180, env=env)
    open_rows = [r for r in feedback.read_rows(tmp_path) if r[4] not in feedback.TERMINAL]
    assert len(open_rows) == 1 and "build jobs" in open_rows[0][8], feedback.read_rows(tmp_path)
    assert st["lane_silent"], st
    con = sqlite3.connect(env.telemetry_file(tmp_path))
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", ("b3", "b3", "lane", "build", iso(now + 240), 1, 1, None))
    con.execute("INSERT INTO lands VALUES (?,?,?)", ("b3", "b3", iso(now + 240)))
    con.commit(); con.close()
    feedback.lane_silent(st, now=now + 300, env=env)
    assert not [r for r in feedback.read_rows(tmp_path) if r[4] not in feedback.TERMINAL], feedback.read_rows(tmp_path)


def test_silent_row_is_not_cleared_by_an_old_land_and_refiled_each_run(tmp_path):
    from swarm.addons import feedback
    import time
    now = 1_700_000_000
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    env = _silent_env(tmp_path, [("old", "lane", "build", iso(now - 3 * 86400), 1, 1, None),
                                 ("b1", "lane", "build", iso(now - 3600), 0, 0, "provider_error"),
                                 ("b2", "lane", "build", iso(now - 1800), 0, 0, "other")])
    st = {}
    feedback.lane_silent(st, now=now, env=env)
    feedback.lane_silent(st, now=now + 60, env=env)
    rows = feedback.read_rows(tmp_path)
    assert [r[4] for r in rows if r[4] in feedback.TERMINAL] == [], rows
    assert len([r for r in rows if r[4] not in feedback.TERMINAL]) == 1, rows


def test_lane_only_excludes_kinds_it_does_not_take_and_closes_its_old_alarm(tmp_path):
    from swarm.addons import feedback
    import time
    now = 1_700_000_000
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    env = _silent_env(tmp_path, [("b1", "codex", "build", iso(now - 3600), 0, 0, None),
                                 ("b2", "codex", "build", iso(now - 1800), 0, 0, None),
                                 ("r1", "codex", "review", iso(now - 3600), 0, 0, None),
                                 ("r2", "codex", "review", iso(now - 1800), 0, 0, None)],
                      lanes={"codex": {"cap": 1, "only": "review,plan"}})
    title = "lane codex: build jobs finished with zero lands in 24h"
    key, _ = feedback.fb_file(title, "bug", "swarm-ops", root=tmp_path)
    st = {"lane_silent": {"codex|build": {"key": key, "lane": "codex", "kind": "build", "opened_at": now - 60}}}
    feedback.lane_silent(st, now=now, env=env)
    rows = feedback.read_rows(tmp_path)
    old = next(r for r in rows if r[0] == key)
    assert old[4] == "dropped" and "not configured for build" in old[9], old
    open_rows = [r for r in rows if r[4] not in feedback.TERMINAL]
    assert [r[8] for r in open_rows] == ["lane codex: review jobs with zero verdicts in 24h"], open_rows
    assert set(st["lane_silent"]) == {"codex|review"}, st


def test_todo_and_ask_rows_go_only_to_configured_files(tmp_path):
    steps, asks = tmp_path / "steps.md", tmp_path / "asks.md"
    steps.write_text("# Mine\n## Now\n- [ ] other\n")
    env = types.SimpleNamespace(DRY=False, sw=_sw(), read=lambda p, default="": p.read_text() if p.exists() else default, log_line=lambda *a: None, ROOT=tmp_path)
    assert op.todo("login", "login again", env=env) == "no site.todo_file" and op.todo("login", env=env) == ""
    op._due_ask({}, "new-row", env=env)
    assert [p.name for p in tmp_path.iterdir()] == ["steps.md"]
    env.sw = _sw(site={"todo_file": str(steps), "todo_heading": "Now", "asks_file": str(asks)})
    assert op.todo("login", "login again", env=env) == "added to steps.md"
    assert steps.read_text() == "# Mine\n## Now\n- [ ] login again\n- [ ] other\n"
    assert op.todo("login", env=env) == "removed from steps.md" and "login" not in steps.read_text()
    op._due_ask({}, "new-row", env=env)
    assert "| 1 |" in asks.read_text() and "ops.due_duties" in asks.read_text()


def _hourly(says, woke=True):
    """(env, calls) for one hourly duty; says[0] is what its check prints."""
    calls = []
    return SimpleNamespace(ROOT=Path("."), DRY=False, sw=SimpleNamespace(load=lambda: {"ops": {"due_duties": ["queue-low"], "due_hourly": ["queue-low"]}}),
                           read=lambda path: "*\tdesk-a\tqueue-low\tcheck", run=lambda *a, **kw: (0, says[0]),
                           wake=lambda who, msg, **k: calls.append("wake") or woke, post=lambda st, who, msg: calls.append("post")), calls


def test_a_standing_hourly_finding_wakes_once_and_backs_off():
    says = ["queue low"]; env, calls = _hourly(says); st, at = {}, []
    for h in range(24):
        for m in ("05", "35"):
            n = len(calls); operator.due(st, f"2026-12-26T{h:02}:{m}Z", env=env)
            if len(calls) > n: at.append(f"{h}:{m}")
    assert at == ["0:05", "1:05", "3:05", "7:05", "15:05"] and set(calls) == {"wake"}   # no bus copy beside a wake that arrived


def test_a_clean_check_after_the_gap_starts_the_backoff_over():
    says = ["queue low"]; env, calls = _hourly(says); st = {}
    for t in ("00:05", "01:05"): operator.due(st, f"2026-12-26T{t}Z", env=env)
    says[0] = ""; operator.due(st, "2026-12-26T02:05Z", env=env)   # inside the 2 h gap: a flap changes nothing
    says[0] = "queue low"; operator.due(st, "2026-12-26T02:35Z", env=env); assert len(calls) == 2
    says[0] = ""; operator.due(st, "2026-12-26T03:05Z", env=env)
    says[0] = "queue low"
    for t in ("04:05", "05:05"): operator.due(st, f"2026-12-26T{t}Z", env=env)
    assert len(calls) == 4   # told at once, then again after 1 h, not 4 h


def test_an_hourly_wake_that_failed_goes_to_the_bus_every_hour():
    env, calls = _hourly(["queue low"], woke=False); st = {}
    for t in ("12:05", "12:35", "13:05"): operator.due(st, f"2026-12-26T{t}Z", env=env)
    assert calls == ["wake", "post"] * 2


def test_due_rows_with_the_same_key_for_different_who_do_not_collide():
    rows = "*\tdesk-a\trule-5\tcheck-a\n*\tdesk-b\trule-5\tcheck-b\n"
    posts = []
    env = SimpleNamespace(ROOT=Path("."), DRY=False, sw=SimpleNamespace(load=lambda: {"ops": {"due_duties": ["rule-5"]}}),
                          read=lambda path: rows, run=lambda *a, **kw: (0, "a" if "check-a" in a[-1] else "b"),
                          wake=lambda *a, **k: False, post=lambda st, who, msg: posts.append((who, msg)), flag=lambda *a: None)
    st = {}
    out = operator.due(st, now="2026-12-26T12:05Z", env=env)
    assert [who for who, _ in posts] == ["desk-a", "desk-b"], out
    assert "rule-5: a" in out and "rule-5: b" in out


def test_fill_loads_structured_holds_and_holds_only_live_repo_wide_ones(tmp_path):
    hold = lambda repo, **kw: {"repo": repo, "owner": "o", "why": "w", "until": "2999-01-01T00:00:00Z", **kw}
    code = (
        "import sys; sys.path.insert(0, 'src')\nfrom swarm.core import config as routing\n"
        "real = routing.load\n"
        f"H = {[hold('/x/whole'), hold('/x/branch', branch='lane/a'), hold('/x/old', until='2000-01-01T00:00:00Z'), 'legacy']!r}\n"
        "def load():\n"
        "    R = dict(real()); R['landing'] = {'hold': H}; return R\n"
        "routing.load = load\n"
        "from swarm import fill\n"
        "print(sorted(fill.HOLD) == sorted(['/x/whole', __import__('os').path.realpath(__import__('os').path.join(__import__('os').path.expanduser(fill.W), 'legacy'))]))\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True)
    assert r.stdout.strip() == "True", r.stdout + r.stderr


def test_auto_brief_off_via_env_and_config(monkeypatch):
    monkeypatch.delenv("SWARM_AUTO_BRIEFS_OFF", raising=False)
    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {}})
    assert ops_loop._auto_brief_off("fixf") and ops_loop._auto_brief_off("selfcheck")   # opt-in

    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {"self_fix": True}})
    assert not ops_loop._auto_brief_off("fixf")
    assert not ops_loop._auto_brief_off("selfcheck")

    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {"self_fix": True, "auto_briefs_off": ["fixf"]}})
    assert ops_loop._auto_brief_off("fixf")
    assert not ops_loop._auto_brief_off("selfcheck")
    assert ops_loop.failure_fixes({}) == "fixf auto-briefs off"

    monkeypatch.setenv("SWARM_AUTO_BRIEFS_OFF", "selfcheck")
    assert ops_loop._auto_brief_off("selfcheck")
    assert ops_loop._self_improve({}) == "selfcheck auto-briefs off"


def test_apt_security_dry_run_runs_no_sudo_and_reports_the_list():
    calls = []
    listing = "libfoo/stable 1.0 amd64 [upgradable from: 0.9]\nlibbar-security/stable 2.0 amd64 [upgradable from: 1.0]\ndocker-ce/stable 3.0 amd64 [upgradable from: 2.0]\n"
    env = SimpleNamespace(DRY=True, run=lambda *a, **k: calls.append(a) or (0, listing))
    assert op.apt_security(env=env) == "apt security 1 to apply"
    assert calls == [("apt", "list", "--upgradable")]
