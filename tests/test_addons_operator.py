"""Direct, fully injected unit tests for swarm.addons.operator (no flat-module imports or live state)."""
import datetime as dt
import json
import pathlib
import sys
import types

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.addons import feedback, operator as op  # noqa: E402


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
        DUE_DUTIES={"rule-2"},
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

    def daily_digest_text(got_now, cost, drift, d, body, loops=""):
        seen["digest_args"] = (got_now, cost, drift, d, body, loops)
        return "DIGEST TEXT"

    env = types.SimpleNamespace(
        pulse_artifact=pulse_artifact,
        atomic_put=lambda name, text: writes.append((name, text)),
        DRY=False,
        timer_drift=lambda: "DRIFT",
        daily_digest_text=daily_digest_text,
        cost_line=lambda day: "COST " + day,
    )
    assert op.write_daily_digest(now, loops="LOOPS", env=env) == "DIGEST TEXT"
    assert writes == [("PULSE.md", "PULSE TEXT"), ("DIGEST.md", "DIGEST TEXT"), ("reports/DIGEST_2026-12-24.md", "DIGEST TEXT")]
    assert seen["digest_args"] == (now, "COST 2026-12-24", "DRIFT", {"now": "2026-12-24 06:00Z"}, "PULSE BODY", "LOOPS")


def test_digest_passes_loop_text_to_injected_writer(tmp_path):
    now = dt.datetime(2026, 12, 24, 2, 0, tzinfo=dt.timezone.utc)
    calls = []
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        loop_line=lambda st: "loops 3h 1:x",
        write_daily_digest=lambda got_now, loops="": calls.append((got_now, loops)) or "digest",
        DRY=False,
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
    assert config.role("launcher") == "" and "site.launcher" in capsys.readouterr().err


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
    out = op.deps_merge({"deps": {"alpha": 1_700_000_000, "beta": 1_700_000_000}}, env=env)

    assert out == "alpha deps merged"
    assert views == ["alpha"] and len(merges) == 1 and merges[0][0] == "alpha"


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


def test_supply_lanes_picks_only_paid_plans_under_half_month(tmp_path):
    from swarm.core import queue as Q
    R = {"lanes": {
        "under": {"billing": "plan", "cap": 2},
        "over": {"billing": "plan", "cap": 2},
        "payg": {"billing": "payg", "cap": 2},
    }}
    quotas = {
        "under": {"held": False, "windows": [{"kind": "monthly", "used_pct": 20.0}, {"kind": "5h", "used_pct": 10.0}]},
        "over": {"held": False, "windows": [{"kind": "monthly", "used_pct": 60.0}]},
    }
    env = types.SimpleNamespace(
        sw=types.SimpleNamespace(status_rows=lambda h: []),
        pool_held=lambda cfg, ln, rows, now: False,
        routing=types.SimpleNamespace(lane_quota=lambda cfg, ln, root, now: quotas[ln]),
        ROOT=tmp_path,
    )
    assert Q.supply_lanes(R, 1_700_000_000.0, env=env) == ["under"]


def test_reboot_is_log_only_unless_apt_reboot_is_true(tmp_path, monkeypatch):
    monkeypatch.setattr(pathlib.Path, "exists", lambda self: str(self) == "/var/run/reboot-required")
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
        apt_security=lambda: "0 security", run=lambda *a: (0, "[]"),
    )
    assert "paused (NO_NUDGE)" in op.upgrades({}, env=uenv)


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


def test_watch_alerts_on_401_credits_stopped_service_and_dedupes(tmp_path):
    from swarm.core import state as core_state
    (tmp_path / "queue").mkdir()
    sent = []
    rows = [
        ["00:01Z", "fw", "j1", "fail rc=1", "HTTP 401 unauthorized"],
        ["00:02Z", "zen", "j2", "fail rc=1", "HTTP 402 insufficient credit"],
    ]
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        sw=types.SimpleNamespace(status_rows=lambda h: rows),
        run=lambda *a: (3, "inactive"),
        jload=lambda p, d: d,
        notify_once=lambda st, k, text: (k not in st.setdefault("sent", set())) and (st["sent"].add(k) or sent.append(k) or True),
    )
    env.watch_causes = lambda st: core_state.watch_causes(st, now=1_700_000_000, env=env)
    st = {}
    out = core_state.watch(st, env=env)
    assert {"key401:fw", "credits:zen", "service"} <= set(sent) and "notified:" in out
    assert core_state.watch(st, env=env) == ""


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


def test_failures_digest_and_fails_view_surface_recent_failures(tmp_path, capsys):
    import sqlite3
    from swarm.addons import views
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


def test_append_ask_gives_unique_ids_and_a_receipt_field(tmp_path):
    import threading
    f = tmp_path / "ASKS.md"
    f.write_text("| 41 | 01-01 00:00Z | old ask | desk-1214 | us | OPEN: see swarm/OPS_LOOP.log | | |\n")
    threads = [threading.Thread(target=op._append_ask, args=(f, "", f"duty failed {i}")) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    rows = [[c.strip() for c in line.strip().strip("|").split("|")] for line in f.read_text().splitlines() if line.startswith("|")]
    ids = [r[0] for r in rows]
    assert len(ids) == len(set(ids)) == 9, ids
    assert all("RECEIPT owed" in r[-1] and r[-2] == r[2 + 1] for r in rows[1:]), rows[1:]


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
    (tmp_path / "out" / "draft-rows-fb-test.deepseek.log").write_text("human: ef3456 needs person\n")
    (drafts / "rows-draft-rows-fb-test.md").write_text("ef3456: x\n")
    monkeypatch.setattr(cfgmod, "role", lambda key: "co-orch" if key == "coordinator" else "")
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
        land_ready=types.SimpleNamespace(post_bus=lambda summary, key, **kw: posted.append((summary, key, kw)) or True),
        said_done=lambda tid: False, flag=lambda st, text: None,
    )
    feedback.feedback({}, env=env)
    assert len(posted) == 2, posted
    by_key = {}
    for summary, key, kw in posted:
        assert kw.get("to") == "co-orch" and kw.get("sender") == "swarm-feedback", posted
        by_key.setdefault(key, []).append(summary)
    assert set(by_key) == {"fb-human-ab12cd", "fb-human-ef3456"}, posted
    assert "needs a person" in by_key["fb-human-ab12cd"][0] and "ab12cd" in by_key["fb-human-ab12cd"][0]
    assert "needs person" in by_key["fb-human-ef3456"][0] and "ef3456" in by_key["fb-human-ef3456"][0]
    assert len(by_key["fb-human-ef3456"]) == 1, posted
    assert not todos and not (tmp_path / "OPERATOR_TODO.md").exists()
    feedback.feedback({}, env=env)
    assert [p[1] for p in posted[2:]] == ["fb-human-ab12cd", "fb-human-ef3456"], posted
