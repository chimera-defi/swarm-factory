"""core/notify and core/scheduler.

Run: python3 -m pytest tests/test_core_notify_scheduler.py -q"""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import swarm.core.notify as notify          # noqa: E402
from swarm.core import settings             # noqa: E402


@pytest.fixture(autouse=True)
def _campaign_hold_off(monkeypatch):
    """The repeat-notice tests pin today's re-fire delivery; the quiet-wakes hold is off unless a test asks for it."""
    monkeypatch.setattr(settings, "SETTINGS", {**settings.SETTINGS, "ops.campaign_hold_s": (0, "")})


def _retired_routing(tmp_path, monkeypatch, status=None):
    import json
    from swarm.core import config

    site = {"retired": {"desk-status": "desk-coord"}}
    if status: site["status"] = status
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": site}))
    monkeypatch.setattr(config, "PATH", routing)
    return config


def test_notify_helpers_load_save_git_crss_and_delivery(tmp_path):
    p = tmp_path / "seen.json"; cp = notify.subprocess.CompletedProcess
    assert notify.notify_load(p, {"empty": True}) == {"empty": True}
    notify.notify_save(p, {"a": {"bus": True}}, indent=1); assert notify.notify_load(p) == {"a": {"bus": True}} and [x.name for x in tmp_path.iterdir()] == ["seen.json"]
    p.write_text("{broken"); assert notify.notify_load(p, {}) == {}
    repo = tmp_path / "repo"; repo.mkdir(); notify.subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert notify.git(tmp_path, "rev-parse", "--is-inside-work-tree")[0] != 0 and notify.git(repo, "rev-parse", "--is-inside-work-tree") == (0, "true")
    ok = lambda cmd, **kw: cp(cmd, 0, stdout='[{"name": "a"}, {"name": "b"}, {}]' if cmd[1] == "ls" else "", stderr="")
    names, data = notify.crss_live("crss", ok, timeout=7); assert names == {"a", "b"} and len(data) == 3 and notify.crss_send("crss", ok, "a", "hi", timeout=7)
    bad = lambda cmd, **kw: cp(cmd, 1, stdout="[]", stderr="")
    def timeout(cmd, **kw): raise notify.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    assert notify.crss_live("crss", bad) == (None, None) and not notify.crss_send("crss", bad, "a", "hi")
    assert notify.crss_live("crss", timeout) == (None, None) and not notify.crss_send("crss", timeout, "a", "hi")
    calls = []
    post = lambda summary, key, **kw: calls.append(("post", kw["to"])) or cp([], 1 if kw["to"] == "bob" else 0, stdout="", stderr="")
    wake = lambda session, summary, **kw: calls.append(("wake", session)) or False
    targets = [{"who": "alice", "bus_to": "alice", "live_s": None}, {"who": "bob", "bus_to": "bob", "live_s": "bob-1221"}]
    done = {}; assert notify.deliver("s", "k", targets, done, 10.0, post=post, wake=wake) is False
    assert done["alice"] == {"bus": True, "at": 10.0} and done.get("bob") == {"tries": 1}
    assert notify.sent(targets[0], done["alice"]) and not notify.sent(targets[1], done.get("bob", {}))
    assert notify.deliver("s", "k", targets, done, 20.0, post=post, wake=wake) is False and calls == [("post", "alice"), ("wake", "bob-1221"), ("wake", "bob-1221")]
    seen = {"j1": {"to": {"desk-a-1221": {"wake": True}, "alice": {"bus": True}}}}
    assert not notify.seen_told(seen, "j1", "desk-a", {"desk-a-1221"}, lambda who, live: None)
    assert notify.seen_told(seen, "j1", "desk-a-1221", {"desk-a-1221"}, lambda who, live: who)
    assert not notify.seen_told(seen, "j1", "nobody", {"desk-a-1221"}, lambda who, live: who)


def _ack_spy(monkeypatch, tmp_path, calls, rc=0):
    bus = tmp_path / "bin" / "bus_cli.py"
    monkeypatch.setattr(notify._config, "site_path", lambda key: bus if key == "bus" else None)
    monkeypatch.setattr(notify, "run_notice", lambda cmd, **kw: calls.append(cmd) or notify.subprocess.CompletedProcess(cmd, rc, stdout="{}", stderr=""))
    return bus


def test_landing_bus_recipient_strips_tmux_prefix_without_registry(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "BUS", _ack_spy(monkeypatch, tmp_path, calls))
    monkeypatch.setattr(notify, "mailboxes", lambda: None)
    session = "mux_worker-1226"
    assert notify.post_bus("tools-repo landed", "land-tools-repo", to=session)
    assert notify.ack_bus("msg-1", session)
    assert [cmd[cmd.index("--recipient") + 1] for cmd in calls] == ["worker-1226"] * 2
    assert notify._target(session, None)["bus_to"] == "worker-1226"
    assert notify.mailbox_of("desk-mux_backup") == "desk-mux_backup"


def test_deliver_acks_the_bus_row_only_after_a_successful_wake(tmp_path, monkeypatch):
    calls, posts, wakes = [], [], []
    bus = _ack_spy(monkeypatch, tmp_path, calls)

    def post(summary, key, **kw):
        posts.append(kw["to"])
        return notify.subprocess.CompletedProcess([], 0, stdout='{"message_id":"msg-1"}', stderr="")

    def wake(session, summary, **kw):
        wakes.append(session)
        return len(wakes) == 2

    target = [{"who": "alice", "bus_to": "alice", "live_s": "alice-1221"}]
    done = {}
    assert notify.deliver("s", "k", target, done, 10.0, post=post, wake=wake) is False
    assert calls == [], "a failed wake leaves the row for the mailbox"
    assert notify.deliver("s", "k", target, done, 20.0, post=post, wake=wake) is True
    assert posts == ["alice"] and wakes == ["alice-1221"] * 2, "the retry wakes without posting again"
    assert calls == [[sys.executable, str(bus), "ack", "--message-id", "msg-1", "--recipient", "alice"]]
    assert done["alice"]["message_id"] == "msg-1" and done["alice"]["wake"] is True


def test_deliver_does_not_repeat_post_or_wake_when_the_ack_fails(tmp_path, monkeypatch):
    calls, posts, wakes = [], [], []
    _ack_spy(monkeypatch, tmp_path, calls, rc=1)
    post = lambda summary, key, **kw: posts.append(kw["to"]) or {"message_id": "msg-2"}
    wake = lambda session, summary, **kw: wakes.append(session) or True
    target = [{"who": "bob", "bus_to": "bob", "live_s": "bob-1221"}]
    done = {}
    assert notify.deliver("s", "k", target, done, 10.0, post=post, wake=wake) is True
    assert notify.deliver("s", "k", target, done, 20.0, post=post, wake=wake) is True
    assert posts == ["bob"] and wakes == ["bob-1221"] and len(calls) == 1


def test_crss_send_suppresses_the_bus_mirror_only_when_requested():
    calls = []
    cp = notify.subprocess.CompletedProcess

    def ok(cmd, **kw):
        calls.append(kw)
        return cp(cmd, 0, stdout="", stderr="")

    assert notify.crss_send("crss", ok, "alice", "hi", timeout=7)
    assert "CRSS_NO_BUS_MIRROR" not in calls[-1].get("env", {})
    assert notify.crss_send("crss", ok, "alice", "hi", timeout=7, no_bus_mirror=True)
    assert calls[-1]["env"]["CRSS_NO_BUS_MIRROR"] == "1"


def test_deliver_suppresses_the_crss_mirror_only_when_a_bus_row_was_posted():
    wakes = []
    post = lambda summary, key, **kw: True

    def wake(session, summary, no_bus_mirror=False):
        wakes.append((session, no_bus_mirror))
        return True

    targets = [
        {"who": "buslive", "bus_to": "buslive", "live_s": "buslive-1221"},
        {"who": "liveonly", "bus_to": None, "live_s": "liveonly-1221"},
    ]
    assert notify.deliver("s", "k", targets, {}, 10.0, post=post, wake=wake) is True
    assert wakes == [("buslive-1221", True), ("liveonly-1221", False)]


def test_status_recipient_maps_a_retired_status_seat(tmp_path, monkeypatch):
    config = _retired_routing(tmp_path, monkeypatch, "desk-status")
    assert config.successor("desk-status") == "desk-coord"
    assert config.successor("live-seat") == "live-seat"
    assert config.status_recipient() == "desk-coord"


def test_notify_watch_add_maps_a_retired_recipient(tmp_path, monkeypatch, capsys):
    import json

    _retired_routing(tmp_path, monkeypatch)
    watches = {"watch": []}
    changed = notify.watch_command(watches, "add", "sw-", "desk-status", "swarm", as_json=True)
    assert changed["watch"] == [{"prefix": "sw-", "to": "desk-coord", "sender": "swarm"}]
    assert json.loads(capsys.readouterr().out)["to"] == "desk-coord"


def test_landed_notify_maps_an_existing_retired_watch_recipient(tmp_path, monkeypatch):
    import json, types
    from swarm.core import state

    _retired_routing(tmp_path, monkeypatch)
    (tmp_path / "notify.json").write_text(json.dumps({"watch": [{"prefix": "watched-", "to": "desk-status", "sender": "swarm"}], "seen": {}}))
    posts = []

    def jload(path, default):
        try: return json.loads(path.read_text())
        except (OSError, ValueError): return default

    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False,
        jload=jload, jsave=lambda path, data: path.write_text(json.dumps(data)),
        status_file=lambda root: root / "STATUS.tsv",
        sr=types.SimpleNamespace(raw_cells=lambda path: [["t", "free", "watched-1", "ok", "commits=1 sha=abc"]]),
        _landed_info=lambda tid, cells: {"id": tid, "lane": cells[1], "verdict": "ok", "commits": "1", "sha": "abc", "detail": "commits=1 sha=abc", "branch": "lane/x"},
        recipient=types.SimpleNamespace(post_bus=lambda text, key, **kw: posts.append(kw) or True, resolve=lambda who, text, fallback: who),
    )
    assert state.landed_notify({}, env=env).startswith("posted 1")
    assert posts and posts[0]["to"] == "desk-coord"


def test_frame_ab_keep_frames_goes_to_audit(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    rows = [("free", "build", "off", 30, 20, 0, 0, 1000, 10), ("free", "build", "rv-batch", 30, 30, 10, 0, 1000, 10)]
    con = types.SimpleNamespace(execute=lambda *a, **kw: types.SimpleNamespace(fetchall=lambda: rows))
    posted = []
    env = types.SimpleNamespace(post=lambda st, to, text: posted.append((to, text)) or True)
    assert scheduler.frame_ab({}, con, "2026-12-20T00:00Z", env=env) == "free/build:rv-batch"
    assert posted and posted[0][0] == "audit"


def _ab_env(posted):
    import types
    return types.SimpleNamespace(post=lambda st, to, text: posted.append((to, text)) or True)


def _ab_con(rows):
    import types
    return types.SimpleNamespace(execute=lambda *a, **kw: types.SimpleNamespace(fetchall=lambda: rows))


def test_frame_ab_says_nothing_when_no_arm_beats_off(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    # the free 12-26 line: identical stats on both arms, 43 vs 43 jobs
    rows = [("free", "build", "off", 43, 28, 10, 0, 1000, 10),
            ("free", "build", "build-frame", 43, 28, 10, 0, 1000, 10)]
    posted = []
    out = scheduler.frame_ab({}, _ab_con(rows), "2026-12-20T00:00Z", env=_ab_env(posted))
    assert out == "" and not posted, (out, posted)


def test_frame_ab_reports_the_frames_lose_outcome_when_landed_favours_off(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    # the vercel 12-26 line: ok 98/95 for rv-frame, landed 8/28 against it
    rows = [("vercel", "rv", "off", 40, 38, 11, 0, 1000, 10),
            ("vercel", "rv", "rv-frame", 40, 39, 3, 0, 1000, 10)]
    posted = []
    out = scheduler.frame_ab({}, _ab_con(rows), "2026-12-20T00:00Z", env=_ab_env(posted))
    assert out == "vercel/rv:off", out
    assert posted and posted[0][0] == "desk-coord" and "frames lose here, turn frames off for this lane" in posted[0][1], posted


def test_frame_ab_never_compares_arms_across_job_kinds(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    rows = [("vercel", "build", "off", 40, 24, 12, 0, 1000, 10),
            ("vercel", "rv", "rv-frame", 40, 39, 3, 0, 1000, 10)]
    posted = []
    out = scheduler.frame_ab({}, _ab_con(rows), "2026-12-20T00:00Z", env=_ab_env(posted))
    assert out == "" and not posted, (out, posted)


def test_frame_ab_posts_a_same_kind_winner(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    rows = [("free", "build", "off", 40, 24, 4, 0, 1000, 10),
            ("free", "build", "build-frame", 40, 36, 12, 0, 1000, 10)]
    posted = []
    out = scheduler.frame_ab({}, _ab_con(rows), "2026-12-20T00:00Z", env=_ab_env(posted))
    assert out == "free/build:build-frame", out
    assert posted and "keep frames on" in posted[0][1] and "audit" == posted[0][0], posted


def test_frame_ab_ties_landed_no_arm_reaches_and_decides_on_ok(tmp_path, monkeypatch):
    import types
    from swarm.core import scheduler

    _retired_routing(tmp_path, monkeypatch, "desk-status")
    rows = [("vercel", "rv", "off", 40, 38, 1, 0, 1000, 10),
            ("vercel", "rv", "rv-frame", 40, 39, 1, 0, 1000, 10)]
    posted = []
    out = scheduler.frame_ab({}, _ab_con(rows), "2026-12-20T00:00Z", env=_ab_env(posted))
    assert out == "vercel/rv:rv-frame", out
    assert posted and posted[0][0] == "audit"


def test_scheduler_insights_records_findings_and_lane_table(tmp_path):
    import sqlite3, types
    import swarm.core.scheduler as scheduler

    db = tmp_path / "telemetry.db"
    sqlite3.connect(db).close()
    recorded = []
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        telemetry_file=lambda r: db,
        status_file=lambda r: r / "STATUS.tsv",
        tele=lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db)),
        insight_since=lambda now: "2026-12-20T00:00Z",
        rv_findings=lambda con, since: [("rv", "k1", "val1", "-", "-")],
        lane_findings=lambda con, since: [],
        wait_findings=lambda con, since: [],
        noop_lane_findings=lambda con, since: [],
        frame_ab=lambda st, con, since: None,
        claude_finding=lambda now: [],
        noop_finding=lambda: [],
        insight=lambda st, kind, key, val, a, b, now=None: recorded.append((kind, key, val)) or key,
        lane_table_rows=lambda st, now: "lane_table rows 1",
    )
    st = {}
    out = scheduler.insights(st, now=1_700_000_000, env=env)
    assert out == "1 findings: k1; lane_table rows 1"
    assert st["insight_prev"] == ["k1"] and recorded == [("rv", "k1", "val1")]


def test_completion_push_tells_each_asker_once_and_retries_only_the_failed_one(tmp_path, monkeypatch):
    import json
    import time
    import types
    from swarm.core import history
    reg = tmp_path / "owners.json"
    reg.write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}, {"mailbox": "bob"}]}))
    monkeypatch.setattr(notify, "REGISTRY", reg)
    monkeypatch.setattr(notify, "_cache", (None, None))
    monkeypatch.setattr(notify, "_live_cache", (0.0, None, None))
    for d in ("queue", "taken", "done"):
        (tmp_path / d).mkdir()
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 300))
    (tmp_path / "STATUS.tsv").write_text("".join(f"{ts}\tfree\t{t}\tfail rc=1\t-\t2s\t-\n" for t in ("c1", "c2")))
    for tid, who in (("c1", "alice"), ("c2", "bob")):
        (tmp_path / "done" / f"{tid}.md").write_text(f"cwd: /tmp\nlane: any\ncampaign: camp-x\nby: {who}\nDo it.\n")
    crss = tmp_path / "crss"
    crss.write_text("#!/bin/sh\necho '[]'\n"); crss.chmod(0o755)
    told = []

    def post(summary, key, **kw):
        told.append(kw["to"])
        return not (kw["to"] == "bob" and told.count("bob") == 1)

    hooks = {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=lambda tid, root: "camp-x", scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: ["c1", "c2"]),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS=str(crss), wake_failed_owners=lambda **k: ""),
        "landed_info": lambda tid, cells: {"verdict": cells[3], "lane": cells[1], "branch": "", "detail": ""},
        "note": lambda *a: None,
        "db_path": lambda root: tmp_path / "telemetry.db",
    }
    monkeypatch.setattr(notify, "HOOKS", hooks)
    monkeypatch.setattr(notify, "ROOT", tmp_path)
    monkeypatch.setattr(notify, "CRSS", str(crss))
    monkeypatch.setattr(notify, "POST", post)
    notify.completion_push(now=time.time())
    notify.completion_push(now=time.time())
    notify.completion_push(now=time.time())
    assert told == ["alice", "bob", "bob"], "a result is never lost and never sent twice"


def _camp_push(tmp_path, monkeypatch, briefs):
    """A completion_push over real rows and briefs: returns (finish a job, push) and the list of messages sent."""
    import json, time, types
    from swarm.core import history, state
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}]}))
    for k, v in (("REGISTRY", tmp_path / "owners.json"), ("_cache", (None, None)), ("_live_cache", (0.0, None, None)), ("ROOT", tmp_path)): monkeypatch.setattr(notify, k, v)
    for d in ("queue", "taken", "done"): (tmp_path / d).mkdir()
    msgs, clock = [], [time.time() - 3600]
    camp = lambda tid, root=None: briefs.get(notify._base(tid))
    env = types.SimpleNamespace(ROOT=tmp_path, _has_successor=lambda tid: False)
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: set())
    monkeypatch.setattr(notify, "live_sessions", lambda ttl=30: frozenset())
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: msgs.append(summary) or True)
    monkeypatch.setattr(notify, "HOOKS", {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=camp, scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: sorted({notify._base(p.stem) for p in (tmp_path / "done").glob("*.md") if camp(p.stem) == cid})),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS="", wake_failures=lambda *a, **k: ""),
        "landed_info": lambda tid, cells: state._landed_info(tid, cells, env=env),
        "note": lambda *a: None, "db_path": lambda root: tmp_path / "none.db"})

    def finish(tid, status="ok", detail="commits=1 sha=abc", push=True):
        clock[0] += 300
        ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(clock[0]))
        with open(tmp_path / "STATUS.tsv", "a") as f: f.write(f"{ts}\tfree\t{tid}\t{status}\t{detail}\t2s\t{tid}.free.log\n")
        (tmp_path / "done" / f"{tid}.md").write_text("cwd: /tmp\nlane: any\nby: alice\nDo it.\n")
        for _ in range(3 * push):
            monkeypatch.setattr(notify.time, "time", lambda: clock[0] + 60)
            notify.completion_push(now=clock[0] + 60)
    return finish, msgs


def test_a_job_added_to_an_announced_campaign_is_announced_once(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c", "a3": "c"})
    finish("a1")
    assert len(msgs) == 1 and "a1 ok" in msgs[0]
    finish("a2")
    assert len(msgs) == 2 and "a2 ok" in msgs[1] and "a1 ok" not in msgs[1], msgs
    keys = []
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: keys.append(key) or msgs.append(summary) or True)
    finish("a3", "fail rc=1", "-"); finish("a3-cont")
    assert len(msgs) == 4 and "a3 ok" in msgs[3], msgs
    assert len(set(keys)) == 2, "the bus drops a second message with the same key"


def test_one_push_reads_the_briefs_once_for_all_campaigns(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {f"j{i}": f"c{i}" for i in range(5)})
    reads = []
    monkeypatch.setattr(notify.HOOKS["campaign"], "scan", lambda root: reads.append(root) or ({}, {}))
    for i in range(4): finish(f"j{i}", push=False)
    finish("j4")
    assert len(msgs) == 5 and len(reads) == 1, (len(msgs), len(reads))   # later pushes have nothing new to look up


def test_a_job_told_alone_before_its_campaign_is_named_is_not_listed_again_by_the_campaign(tmp_path, monkeypatch):
    briefs = {"a1": "", "a2": "c"}
    finish, msgs = _camp_push(tmp_path, monkeypatch, briefs)
    finish("a1")
    assert len(msgs) == 1 and "swarm job a1 ok" in msgs[0], msgs
    briefs["a1"] = "c"
    finish("a2")
    assert len(msgs) == 2 and "a2 ok" in msgs[1] and "a1 ok" not in msgs[1], msgs


def test_a_failed_announcement_names_every_new_job_again(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c", "a3": "c"})
    finish("a1"); finish("a2", push=False)
    tries = []
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: tries.append(summary) or len(tries) > 1)
    finish("a3")
    assert len(tries) == 2 and all("a2 ok" in t and "a3 ok" in t for t in tries), tries


def test_a_job_added_after_an_old_mark_or_a_half_delivery_is_told_to_everyone(tmp_path, monkeypatch):
    import json
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c", "b2": "c", "a3": "c"})
    finish("a1", push=False)
    (tmp_path / notify.SEEN_F).write_text(json.dumps({"campaign:c": {"at": notify.time.time() - 3000, "verdict": "campaign-done"}}))   # a mark from before the "to" field
    monkeypatch.setattr(notify, "asker_of", lambda tid, *a, **k: "bob" if tid == "a2" else "alice")
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}, {"mailbox": "bob"}]}))
    got, down = [], [True]
    def post(summary, key, **kw):
        to = kw.get("recipient") or kw.get("to")
        if to == "bob" and down[0]: return False
        got.append((to, summary)); return True
    monkeypatch.setattr(notify, "POST", post)
    finish("a2", push=False); finish("b2")
    assert len(got) == 1 and got[0][0] == "alice" and "a2 ok" in got[0][1] and "b2 ok" in got[0][1], got   # bob's failed; alice is not told twice
    down[0] = False
    finish("a3")
    assert {to for to, m in got if "a3 ok" in m} == {"alice", "bob"}, got


def test_a_campaign_part_renotice_lists_only_new_jobs_to_a_delivered_target_and_retries_the_failed_one(tmp_path, monkeypatch):
    import json
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c", "b2": "c", "a3": "c"})
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}, {"mailbox": "bob"}]}))
    monkeypatch.setattr(notify, "_cache", (None, None))
    monkeypatch.setattr(notify, "asker_of", lambda tid, *a, **k: "bob" if tid == "a2" else "alice")
    got, down = [], [True]
    def post(summary, key, **kw):
        to = kw.get("recipient") or kw.get("to")
        if to == "bob" and down[0]: return False
        got.append((to, key, summary)); return True
    monkeypatch.setattr(notify, "POST", post)
    finish("a1", push=False); finish("a2", push=False); finish("b2")
    assert [(to, "a2 ok" in m) for to, _k, m in got] == [("alice", True)], got   # bob's delivery failed: campaign-part
    down[0] = False
    finish("a3")
    alice = [m for to, _k, m in got if to == "alice"][-1]
    bob = [m for to, _k, m in got if to == "bob"][-1]
    assert "a3 ok" in alice and "a2 ok" not in alice and "b2 ok" not in alice and ", 1 new" in alice, alice   # only the job not already delivered to alice
    assert "a3 ok" in bob and "a2 ok" in bob, bob   # the failed target is retried and also gets the new job


def test_a_campaign_notice_to_two_targets_uses_a_distinct_bus_key_per_recipient(tmp_path, monkeypatch):
    import json
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}, {"mailbox": "bob"}]}))
    monkeypatch.setattr(notify, "_cache", (None, None))
    monkeypatch.setattr(notify, "asker_of", lambda tid, *a, **k: "bob" if tid == "a2" else "alice")
    got, bus = [], {}
    def post(summary, key, **kw):
        to = kw.get("recipient") or kw.get("to")
        if key in bus and bus[key] != (to, summary): return False   # the bus: one key, one (recipient, summary), else IDEMPOTENCY_CONFLICT
        bus[key] = (to, summary); got.append((to, key, summary)); return True
    monkeypatch.setattr(notify, "POST", post)
    finish("a1", push=False); finish("a2")
    assert {to for to, _k, _m in got} == {"alice", "bob"}, got
    assert len({k for _to, k, _m in got}) == len(got), got


def test_a_job_that_ends_during_a_push_is_told_at_the_next_one(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a2", "start", push=False)   # its brief is done, its end row was not there when the rows were read
    finish("a1")
    assert len(msgs) == 1 and "a2 state=start" in msgs[0], msgs
    finish("a2")
    assert len(msgs) == 2 and "a2 ok" in msgs[1], msgs


def test_a_finished_refill_check_names_its_report(monkeypatch):
    monkeypatch.setattr(notify, "brief_text_of", lambda tid: "cwd: /x\nlane: any\noutput: /r/7.md\nCheck it.\n")
    assert "report=/r/7.md (act on its NEXT: line)" in notify._line("refill-7-1228", {"verdict": "ok"})
    assert "report=" not in notify._line("refill-7-1228", {"verdict": "fail"}) and "report=" not in notify._line("bf-7", {"verdict": "ok"})


def test_a_refill_completion_wakes_only_when_the_reports_next_line_changes(tmp_path, monkeypatch):
    import json, time, types
    from swarm.core import history
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}]}))
    for k, v in (("REGISTRY", tmp_path / "owners.json"), ("_cache", (None, None)), ("_live_cache", (0.0, None, None)), ("ROOT", tmp_path)): monkeypatch.setattr(notify, k, v)
    for d in ("queue", "taken", "done"): (tmp_path / d).mkdir()
    report = tmp_path / "ledger" / "refill" / "1269.md"; report.parent.mkdir(parents=True)
    msgs, wakes, posts, clock, cids = [], [], [], [time.time() - 3600], {}
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: {"alice"})
    monkeypatch.setattr(notify, "live_sessions", lambda ttl=30: frozenset({"alice"}))
    monkeypatch.setattr(notify, "send_crss", lambda session, msg, **kw: wakes.append(session) or True)
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: posts.append(kw["to"]) or msgs.append(summary) or True)
    monkeypatch.setattr(notify, "HOOKS", {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=lambda tid, root=None: cids.get(notify._base(tid)), scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: [k for k, v in cids.items() if v == cid]),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS="", wake_failures=lambda *a, **k: ""),
        "landed_info": lambda tid, cells: {"verdict": cells[3], "lane": cells[1], "branch": "", "detail": cells[4]},
        "note": lambda *a: None, "db_path": lambda root: tmp_path / "none.db"})

    def finish(tid, stamp, next_line):
        cid = f"refill-{stamp}-alice"; cids[tid] = cid
        report.write_text(f"CLOSE: bus:1\nNEXT: {next_line}\n")
        clock[0] += 300
        ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(clock[0]))
        with open(tmp_path / "STATUS.tsv", "a") as f: f.write(f"{ts}\tfree\t{tid}\tok\tcommits=0\t2s\t{tid}.free.log\n")
        (tmp_path / "done" / f"{tid}.md").write_text(f"cwd: /tmp\nlane: any\nby: alice\ncampaign: {cid}\noutput: {report}\nCheck row 1269.\n")
        for _ in range(3):
            monkeypatch.setattr(notify.time, "time", lambda: clock[0] + 60)
            notify.completion_push(now=clock[0] + 60)

    finish("refill-1269-01011200", "01011200", "wait for owner: land lane/x")
    assert posts == ["alice"] and len(msgs) == 1 and wakes == [], (posts, msgs, wakes)
    finish("refill-1269-01011213", "01011213", "wait for owner: land lane/x")
    assert posts == ["alice"] and len(msgs) == 1 and wakes == [], "the same NEXT wakes nobody again"
    assert report.exists() and "CLOSE: bus:1" in report.read_text(), "the report receipt stays on disk"
    finish("refill-1269-01011226", "01011226", "operator: close ASKS 1269")
    assert posts == ["alice", "alice"] and len(msgs) == 2 and "campaign refill-01011226-alice done" in msgs[-1], (posts, msgs)


def test_a_campaign_notice_is_not_repeated_for_a_seen_member_and_a_failed_retry_is(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a1", push=False); finish("a2", "skipped", "target already landed")
    assert len(msgs) == 1 and "a2 state=skipped" in msgs[0], msgs
    finish("a1-cont", "fail rc=1", "-")
    assert len(msgs) == 2 and "a1 fail rc=1" in msgs[1], msgs


def test_a_repeat_campaign_notice_lists_only_new_jobs_and_failures(tmp_path, monkeypatch):
    import re
    briefs = {"a1": "c", "a2": "ASKS c", "a3": "ASKS c"}
    finish, msgs = _camp_push(tmp_path, monkeypatch, briefs)
    camp = notify.HOOKS["campaign"]

    def norm(s): return re.sub(r"(?i)^asks?[-_ #]*", "", (s or "").strip()).lower()
    monkeypatch.setattr(camp, "members", lambda cid, *a, **k: sorted({notify._base(p.stem) for p in (tmp_path / "done").glob("*.md") if norm(briefs.get(notify._base(p.stem))) == norm(cid)}))
    finish("a1", push=False); finish("a1")
    first = msgs[-1]
    assert "a1 ok" in first
    finish("a2", push=False); finish("a2")
    repeat = msgs[-1]
    assert "a2 ok" in repeat and "a1 ok" not in repeat and ", 1 new" in repeat, repeat   # only the job added after the campaign was announced
    finish("a3", "fail rc=1", "-")
    repeat2 = msgs[-1]
    assert "a3 fail rc=1" in repeat2 and "a1 ok" not in repeat2 and "a2 ok" not in repeat2, repeat2   # plus failures, never the full job list again


def test_a_landed_campaign_member_outside_the_status_tail_still_reads_ok(tmp_path, monkeypatch):
    import time
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"old": "c", "a1": "c"})
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 10000))
    (tmp_path / "done" / "old.md").write_text("cwd: /tmp\nlane: any\ncampaign: c\nby: alice\nDo it.\n")
    with open(tmp_path / "STATUS.tsv", "a") as f:
        f.write(f"{ts}\tfree\told\tok\tcommits=1 sha=abc\t2s\told.free.log\n")
        f.write("".join(f"{ts}\tfree\tfiller-{i}\tstart\t-\t1s\t-\n" for i in range(6000)))
    finish("a1")
    assert msgs and "old ok" in msgs[0] and "state=?" not in msgs[0], msgs


def test_with_crss_unreadable_the_asking_session_is_still_tried(monkeypatch):
    monkeypatch.setattr(notify, "mailboxes", lambda: set())
    assert notify._target("ann-1221", None)["live_s"] == "ann-1221"
    assert notify._target("ann-1221", ({"bob"}, [])[0]) is None


@pytest.mark.parametrize("tid, status, hours, told", [("rv-solo", "reviewed", 3, 0), ("rv-solo", "reviewed", 1, 1), ("rv-solo", "ok", 3, 0), ("check-x", "reviewed", 3, 0), ("d1", "dropped", 3, 0), ("d1", "ok", 3, 1)])
def test_an_old_review_or_drop_wakes_nobody(tmp_path, monkeypatch, tid, status, hours, told):
    import time
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    finish(tid, status, "land", push=False)
    notify.completion_push(now=time.time() - 3300 + hours * 3600)
    assert len(msgs) == told, msgs


def test_a_review_without_a_build_tells_its_asker_and_one_with_a_build_stays_silent(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"rv-solo": "c"})
    finish("rv-solo", "reviewed", "fix first")
    assert len(msgs) == 1 and "reviewed" in msgs[0] and "fix first" in msgs[0], msgs
    finish("rv-pr-410", "reviewed", "land")
    assert len(msgs) == 2 and "rv-pr-410" in msgs[1], msgs
    finish("b1"); finish("rv-b1", "reviewed", "land")
    assert len(msgs) == 3 and "b1 ok" in msgs[2], msgs


@pytest.mark.parametrize("live, woken", [
    ([{"name": "ann-1221"}], ["ann-1221"]),
    ([{"name": "ann-1221", "state": "parked"}], []),
    ([{"name": "ann-desk"}, {"name": "ann-1221"}], []),
    ([{"name": "bob"}], []),   # the owner's session is finished
])
def test_nudge_wakes_only_a_working_owner_never_a_parked_finished_or_desk_session(tmp_path, monkeypatch, live, woken):
    monkeypatch.setattr(notify, "OWNER", {"ann": ["repo"]})
    monkeypatch.setattr(notify, "BASE_OWNERS", {"ann"})
    monkeypatch.setattr(notify, "DESK", {"ann": "ann-desk"})
    monkeypatch.setattr(notify, "FALLBACK", "nobody")
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: ({x["name"] for x in live}, live))
    monkeypatch.setattr(notify, "wake_failures", lambda *a: None)
    clock, sent = [1_800_000_000.0], []
    ctx = notify.NudgeCtx(root=tmp_path, crss="", now=lambda: clock[0], rows_fn=lambda: [["repo", "lane/x-swarm", "1", "land", "none", "READY", ""]],
                          status_rows_fn=list, row_stamp=None, brief_owner=None, resolve_recipient=None, send_fn=lambda to, msg: sent.append(to) or True,
                          held_fn=set, tested_prs_fn=dict, is_automated=None, seen_file=None, base_of=None, pending_bases=None)
    notify.nudge_main(ctx)
    assert sent == [], "nothing has waited 24 h yet"
    clock[0] += 25 * 3600
    notify.nudge_main(ctx)
    assert sent == woken
    assert "lane/x-swarm" in (tmp_path / "DIGEST" / "ann.md").read_text(), "the digest is written either way"


def test_owner_nudge_backs_off_while_unanswered_and_resets_when_a_branch_leaves(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(notify, "OWNER", {"ann": ["repo"]})
    monkeypatch.setattr(notify, "BASE_OWNERS", {"ann"})
    monkeypatch.setattr(notify, "DESK", {})
    monkeypatch.setattr(notify, "FALLBACK", "nobody")
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: ({"ann-1221"}, [{"name": "ann-1221"}]))
    monkeypatch.setattr(notify, "wake_failures", lambda *a: None)
    clock, sent = [1_800_000_000.0], []
    x, y = ["repo", "lane/x-swarm", "1", "land", "none", "READY", ""], ["repo", "lane/y-swarm", "1", "land", "none", "READY", ""]
    rows = [x, y]
    ctx = notify.NudgeCtx(root=tmp_path, crss="", now=lambda: clock[0], rows_fn=lambda: list(rows),
                          status_rows_fn=list, row_stamp=None, brief_owner=None, resolve_recipient=None, send_fn=lambda to, msg: sent.append(to) or True,
                          held_fn=set, tested_prs_fn=dict, is_automated=None, seen_file=None, base_of=None, pending_bases=None)
    notify.nudge_main(ctx)
    clock[0] += 25 * 3600; notify.nudge_main(ctx)
    assert len(sent) == 1 and json.loads((tmp_path / "nudge_owners.json").read_text())["ann"]["gap"] == 12 * 3600
    clock[0] += 11 * 3600; notify.nudge_main(ctx)
    assert len(sent) == 1, "within the doubled gap"
    clock[0] += 2 * 3600; notify.nudge_main(ctx)
    st = json.loads((tmp_path / "nudge_owners.json").read_text())["ann"]
    assert len(sent) == 2 and st["unanswered"] == 2 and st["gap"] == 24 * 3600
    clock[0] += 12 * 3600; notify.nudge_main(ctx)
    assert len(sent) == 2, "within the 24h gap"
    rows[:] = [y]; notify.nudge_main(ctx)
    st = json.loads((tmp_path / "nudge_owners.json").read_text())["ann"]
    assert len(sent) == 3 and st["unanswered"] == 1 and st["gap"] == 12 * 3600, "a branch leaving resets the backoff and nudges at once"


def test_nudge_never_reports_a_dropped_ready_row(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "OWNER", {"ann": ["repo"]})
    monkeypatch.setattr(notify, "BASE_OWNERS", {"ann"})
    monkeypatch.setattr(notify, "DESK", {})
    monkeypatch.setattr(notify, "FALLBACK", "nobody")
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: ({"ann-1221"}, [{"name": "ann-1221"}]))
    monkeypatch.setattr(notify, "wake_failures", lambda *a: None)
    (tmp_path / "dropped.tsv").write_text("lane/x-swarm\tvoid\t\n")
    clock, sent = [1_800_000_000.0], []
    row = [["repo", "lane/x-swarm", "1", "land", "none", "READY", ""]]
    ctx = notify.NudgeCtx(root=tmp_path, crss="", now=lambda: clock[0], rows_fn=lambda: row,
                          status_rows_fn=list, row_stamp=None, brief_owner=None, resolve_recipient=None, send_fn=lambda to, msg: sent.append(to) or True,
                          held_fn=set, tested_prs_fn=dict, is_automated=None, seen_file=None, base_of=None, pending_bases=None)
    notify.nudge_main(ctx)
    clock[0] += 25 * 3600
    notify.nudge_main(ctx)
    assert sent == []
    assert not (tmp_path / "DIGEST" / "ann.md").exists()


def test_sweep_line_flags_only_the_largest_day_on_day_rise(tmp_path, monkeypatch):
    import types
    import swarm.core.scheduler as scheduler
    from swarm.core.landing import archive

    def env_with(daily):
        st = {"exceptions": []}
        env = types.SimpleNamespace(ROOT=tmp_path, SWEEP_INTERVAL_S=0, SWEEP_WORK_CACHE_S=1, GIB=1,
                                    DRY=True, sw=types.SimpleNamespace(load=lambda: {}), sweep_queue_counts=lambda: dict(total=0, any=0, rb=0, rv=0, res=0),
                                    pulse=types.SimpleNamespace(running_counts=lambda *a, **k: {}, ready_count=lambda *a: 0),
                                    sweep_paid=lambda: (False, "no PAID_STOP", []), sweep_work_bytes=lambda *a, **k: 0,
                                    sweep_merges_per_hour=lambda now: 0, sweep_finished_unmerged=lambda: 0,
                                    sweep_offload_count=lambda now: 0, sweep_restart=lambda: "-",
                                    sweep_work_fmt=lambda n: "0", north_star=lambda now: "north",
                                    sweep_flag=lambda s, t: s.setdefault("exceptions", []).append(t), archive=archive)
        monkeypatch.setattr(archive, "backlog_daily", lambda *a, **k: daily)
        return st, env

    st, env = env_with({"big": {"today": 40, "yesterday": 28, "change": 12}, "small": {"today": 5, "yesterday": 4, "change": 1}})
    scheduler.sweep_line(st, now=1_700_000_000, env=env)
    assert [x for x in st["exceptions"] if "unmerged up" in x] == ["sweep: unmerged up 12 to 40 in big"]
    st, env = env_with({"big": {"today": 28, "yesterday": 40, "change": -12}})
    scheduler.sweep_line(st, now=1_700_000_000, env=env)
    assert not [x for x in st["exceptions"] if "unmerged up" in x]
    st, env = env_with({"big": {"today": 40, "yesterday": None, "change": None}})
    scheduler.sweep_line(st, now=1_700_000_000, env=env)
    assert not [x for x in st["exceptions"] if "unmerged up" in x]


def test_wake_line_carries_log_and_verdict_path(tmp_path, monkeypatch):
    import types
    monkeypatch.setattr(notify, "ROOT", tmp_path)
    monkeypatch.setattr(notify, "HOOKS", {"land_ready": types.SimpleNamespace(verdict=lambda *a, **k: "")})
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "rv-j1.md").write_text("VERDICT: land\n")
    line = notify._line("j1", {"verdict": "ok", "lane": "free", "branch": "lane/j1-swarm", "detail": "commits=1", "log": "j1.free.log"})
    assert "log=j1.free.log" in line and "verdict=reports/rv-j1.md" in line, line


def test_a_finished_retry_notice_names_its_real_branch_and_already_landed(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    monkeypatch.setattr(notify.HOOKS["land_ready"], "verdict", lambda *a, **k: "land", raising=False)
    monkeypatch.setattr(notify.HOOKS["land_ready"], "landed_set", lambda *a, **k: {"lane/bugs-x-retry-swarm"}, raising=False)
    finish("bugs-x-retry", "ok", "commits=2 sha=bdb67825")
    assert msgs and "branch=lane/bugs-x-retry-swarm" in msgs[-1] and "already landed" in msgs[-1], msgs
    assert "branch=lane/bugs-x-swarm" not in msgs[-1], msgs


def _push_case(tmp_path, monkeypatch, submitter, brief, verdict="ok", tid="demo-job", mailboxes=(), live=("live-1", "owner-1"), queue_briefs=()):
    import json, sqlite3, time, types
    from swarm.core import history
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": m} for m in mailboxes]}))
    monkeypatch.setattr(notify, "REGISTRY", tmp_path / "owners.json")
    monkeypatch.setattr(notify, "_cache", (None, None))
    monkeypatch.setattr(notify, "_live_cache", (0.0, None, None))
    for d in ("queue", "taken", "done"): (tmp_path / d).mkdir()
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 60))
    (tmp_path / "STATUS.tsv").write_text(f"{ts}\tfree\t{tid}\tok\tcommits=1 sha=abc\t2s\t{tid}.free.log\n")
    (tmp_path / "done" / f"{tid}.md").write_text(brief)
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE job_submitters (id TEXT PRIMARY KEY, submitter TEXT, brief_id TEXT)")
    con.execute("INSERT INTO job_submitters VALUES (?,?,?)", (f"{tid}|free|{ts}", submitter, tid))
    con.commit(); con.close()
    wakes, posts = [], []
    for qid, qtext in queue_briefs: (tmp_path / "queue" / f"{qid}.md").write_text(qtext)
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: set(live))
    monkeypatch.setattr(notify, "live_sessions", lambda ttl=30: frozenset(live))
    monkeypatch.setattr(notify, "send_crss", lambda session, msg, **kw: wakes.append(session) or True)
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: posts.append(kw["to"]) or notify.subprocess.CompletedProcess([], 0, stdout="{}", stderr=""))
    monkeypatch.setattr(notify, "HOOKS", {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=lambda tid, root: None, scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: []),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS="", wake_failures=lambda *a, **k: ""),
        "landed_info": lambda tid, cells: {"verdict": verdict if verdict != "ok" else cells[3], "lane": cells[1], "branch": "lane/demo-job-swarm", "detail": cells[4], "sha": "abc", "commits": "1"},
        "note": lambda *a: None,
        "db_path": lambda root: db,
    })
    monkeypatch.setattr(notify, "ROOT", tmp_path)
    notify.completion_push(now=time.time())
    return wakes, posts

def test_a_review_job_with_no_build_wakes_the_status_seat(tmp_path, monkeypatch):
    monkeypatch.setattr(notify._config, "status_recipient", lambda: "owner-1")
    wakes, _ = _push_case(tmp_path, monkeypatch, "owner-1", "cwd: /w/repo\nlane: free\nby: owner-1\nDo the work.\n", tid="rv-demo")
    assert wakes == ["owner-1"], wakes


def test_live_submitter_with_no_mailbox_is_woken(tmp_path, monkeypatch):
    wakes, posts = _push_case(tmp_path, monkeypatch, "mux_live-1", "cwd: /w/repo\nlane: free\nDo the work.\n", verdict="fail rc=1")
    assert wakes == ["live-1"], wakes
    assert posts == [], "a live queuing session without a mailbox is woken directly"
    assert notify._target("mux_live-1", frozenset({"live-1"}))["live_s"] == "live-1"


def test_gone_submitter_is_not_woken_and_falls_back_to_owner(tmp_path, monkeypatch):
    wakes, posts = _push_case(tmp_path, monkeypatch, "mux_gone-1", "cwd: /w/repo\nlane: free\nby: owner-1\nDo the work.\n", verdict="fail rc=1")
    assert wakes == ["owner-1"], wakes
    assert notify._target("gone-1", frozenset({"owner-1"})) is None
    ask = "cwd: /w/repo\nlane: free\nby: owner-1\nDo it.\n"
    assert notify.wake_line(ask) == "you will be woken: owner-1"
    monkeypatch.setattr(notify, "live_sessions", lambda: frozenset())   # crss ls timed out: the session may well be live
    assert "is not a live session" not in notify.wake_line(ask) and "owner-1 is tried" in notify.wake_line(ask)
    monkeypatch.setattr(notify, "live_sessions", lambda: frozenset({"other"}))
    assert notify.wake_line(ask) == "no wake: owner-1 is not a live session"


def test_queue_under_ten_for_ten_minutes_wakes_the_listed_sessions_once(tmp_path, monkeypatch):
    import types
    import swarm.core.scheduler as scheduler

    (tmp_path / "queue").mkdir()
    def fill(n):
        for p in (tmp_path / "queue").glob("*.md"): p.unlink()
        for i in range(n): (tmp_path / "queue" / f"b{i}.md").write_text("")
    woken = []
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, wake=lambda s, msg: woken.append(s) or True)
    st, t0 = {}, 1_700_000_000
    monkeypatch.setitem(settings.SETTINGS, "ops.queue_low_wake", (["desk-a", "desk-b"], ""))
    fill(3)
    assert scheduler.queue_low_wake(st, now=t0, env=env) == ""
    assert scheduler.queue_low_wake(st, now=t0 + 599, env=env) == "" and woken == []
    assert scheduler.queue_low_wake(st, now=t0 + 600, env=env) == "woke desk-a, desk-b: queue 3 under 10"
    assert woken == ["desk-a", "desk-b"]
    assert scheduler.queue_low_wake(st, now=t0 + 1200, env=env) == "" and woken == ["desk-a", "desk-b"]
    fill(10)
    assert scheduler.queue_low_wake(st, now=t0 + 1300, env=env) == "" and "queue_low_woke" not in st
    fill(2)
    scheduler.queue_low_wake(st, now=t0 + 1400, env=env)
    assert scheduler.queue_low_wake(st, now=t0 + 2000, env=env) != "" and woken[2:] == ["desk-a", "desk-b"]


def _automated_asker(monkeypatch, recorded):
    monkeypatch.setattr(notify, "is_automated", lambda tid: True)
    monkeypatch.setattr(notify, "recorded_of", lambda tid, base: recorded)
    monkeypatch.setattr(notify, "by_of", lambda text: None)


def test_asker_of_maps_a_retired_seat_to_its_successor(tmp_path, monkeypatch):
    _retired_routing(tmp_path, monkeypatch)
    _automated_asker(monkeypatch, "desk-status")
    monkeypatch.setattr(notify, "mailboxes", lambda: frozenset({"desk-coord"}))
    assert notify.asker_of("j1", "j1") == "desk-coord"


def test_asker_of_leaves_a_seat_not_in_the_retired_map(tmp_path, monkeypatch):
    _retired_routing(tmp_path, monkeypatch)
    _automated_asker(monkeypatch, "live-seat")
    monkeypatch.setattr(notify, "mailboxes", lambda: frozenset({"live-seat"}))
    assert notify.asker_of("j1", "j1") == "live-seat"


def test_the_production_bus_guard_covers_the_configured_bus(monkeypatch):
    monkeypatch.setattr(notify, "_BUS_HOMES", ["/srv/bus"]); monkeypatch.setattr(notify, "_BUS_NAMES", ["bus_cli.py"])
    assert notify._prod_notice(["python3", "/anywhere/bin/bus_cli.py", "post"])
    assert notify._prod_notice(["python3", "bin/bus_cli.py"])
    assert notify._prod_notice(["python3", "/srv/bus/bin/other.py"])
    assert notify._prod_notice(["crss", "send"]) and not notify._prod_notice(["git", "status"])


def test_without_a_bus_a_notice_runs_the_configured_command_or_goes_to_the_log(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setattr(notify, "BUS", None)
    assert notify.post_bus("a {to} b", "k1", to="ann") and "notice for ann: a {to} b" in capsys.readouterr().err
    monkeypatch.setitem(settings.SETTINGS, "site.notify_cmd", (["sh", "-c", 'printf "%s|%s|%s" "$1" "$2" "$3" > "$4"', "sh", "{to}", "{subject}", "{text}", str(out)], ""))
    assert notify.post_bus("a {to} b", "k1", to="ann") and out.read_text() == "ann|k1|a {to} b"
    monkeypatch.setitem(settings.SETTINGS, "site.notify_cmd", (["false"], ""))
    assert notify.post_bus("x", "k2", to="ann") is False


def test_a_campaign_of_only_quiet_drops_sends_nothing(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a1", "dropped", "superseded-by:j9 by=carol", push=False)
    finish("a2", "dropped", "dup-of:j8 by=carol")
    assert msgs == [], msgs
    notify.completion_push(now=notify.time.time() + 3600)
    assert msgs == [], msgs   # marked announced: the retry does not re-announce it


def test_a_campaign_with_an_ok_member_still_wakes_and_may_list_the_drop(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a1", "dropped", "superseded-by:j9 by=carol", push=False)
    finish("a2", "ok", "commits=1 sha=abc")
    assert msgs and "campaign c done" in msgs[-1] and "a2 ok" in msgs[-1], msgs


def test_a_failed_member_after_quiet_drops_still_wakes(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c", "a3": "c"})
    finish("a1", "dropped", "dup-of:j8 by=carol", push=False)
    finish("a2", "dropped", "landed:abc by=carol", push=False)
    finish("a3", "fail rc=1", "-")
    assert msgs and "a3 fail" in msgs[-1], msgs


def _camp_live_push(tmp_path, monkeypatch, briefs, live=("alice",)):
    """_camp_push with live sessions: returns (finish, msgs, wakes, posts)."""
    import json, time, types
    from swarm.core import history, state
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": [{"mailbox": "alice"}]}))
    for k, v in (("REGISTRY", tmp_path / "owners.json"), ("_cache", (None, None)), ("_live_cache", (0.0, None, None)), ("ROOT", tmp_path)): monkeypatch.setattr(notify, k, v)
    for d in ("queue", "taken", "done"): (tmp_path / d).mkdir()
    msgs, wakes, posts, clock = [], [], [], [time.time() - 3600]
    camp = lambda tid, root=None: briefs.get(notify._base(tid))
    env = types.SimpleNamespace(ROOT=tmp_path, _has_successor=lambda tid: False)
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: set(live))
    monkeypatch.setattr(notify, "live_sessions", lambda ttl=30: frozenset(live))
    monkeypatch.setattr(notify, "send_crss", lambda session, msg, **kw: wakes.append(session) or True)
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: posts.append(kw["to"]) or msgs.append(summary) or True)
    monkeypatch.setattr(notify, "HOOKS", {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=camp, scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: sorted({notify._base(p.stem) for p in (tmp_path / "done").glob("*.md") if camp(p.stem) == cid})),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS="", wake_failures=lambda *a, **k: ""),
        "landed_info": lambda tid, cells: state._landed_info(tid, cells, env=env),
        "note": lambda *a: None, "db_path": lambda root: tmp_path / "none.db"})

    def finish(tid, status="ok", detail="commits=1 sha=abc", push=True):
        clock[0] += 300
        ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(clock[0]))
        with open(tmp_path / "STATUS.tsv", "a") as f: f.write(f"{ts}\tfree\t{tid}\t{status}\t{detail}\t2s\t{tid}.free.log\n")
        (tmp_path / "done" / f"{tid}.md").write_text("cwd: /tmp\nlane: any\nby: alice\nDo it.\n")
        for _ in range(3 * push):
            monkeypatch.setattr(notify.time, "time", lambda: clock[0] + 60)
            notify.completion_push(now=clock[0] + 60)
    return finish, msgs, wakes, posts


def test_all_ok_campaign_posts_bus_row_and_does_not_wake(tmp_path, monkeypatch):
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c"})
    finish("a1")
    assert wakes == [], wakes
    assert posts == ["alice"], posts   # bus row only
    assert msgs and "campaign c done" in msgs[-1] and "a1 ok" in msgs[-1], msgs


def test_an_ok_campaign_without_waiters_posts_bus_row_only_even_with_a_nonquiet_rv(tmp_path, monkeypatch):
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c"})
    monkeypatch.setattr(notify.HOOKS["land_ready"], "verdict", lambda *a, **k: "fix")
    finish("a1")
    assert wakes == [], wakes
    assert posts == ["alice"], posts
    assert msgs and "campaign c done" in msgs[-1] and "a1 ok" in msgs[-1], msgs


def test_an_automated_failed_member_still_wakes(tmp_path, monkeypatch):
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"rv-a1": "c"})
    finish("rv-a1", "fail rc=1", "-")
    assert wakes == ["alice"], wakes
    assert posts == ["alice"], posts


def test_one_failed_member_still_wakes(tmp_path, monkeypatch):
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a1", push=False)
    finish("a2", "fail rc=1", "-")
    assert wakes == ["alice"], wakes
    assert posts == ["alice"], posts


def test_a_waits_on_member_still_wakes(tmp_path, monkeypatch):
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c"})
    (tmp_path / "queue" / "next.md").write_text("cwd: /tmp\nlane: any\nafter: a1\nDo it.\n")
    finish("a1")
    assert wakes == ["alice"], wakes


def test_an_on_done_member_still_wakes(tmp_path, monkeypatch):
    import json
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c"})
    (tmp_path / notify.ONDONE_F).write_text(json.dumps({"a1": {"who": "alice", "at": 1}}))
    finish("a1")
    assert wakes == ["alice"], wakes


def test_no_mailbox_campaign_target_is_unchanged(tmp_path, monkeypatch):
    import json
    finish, msgs, wakes, posts = _camp_live_push(tmp_path, monkeypatch, {"a1": "c"}, live=())
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": []}))
    monkeypatch.setattr(notify, "_cache", (None, None))
    finish("a1", push=False)
    out = notify.completion_push(now=notify.time.time() + 60)
    assert wakes == [] and posts == [], (wakes, posts)
    assert "no mailbox" in out, out


def test_a_campaign_refire_within_the_hold_reaches_the_asker_once(tmp_path, monkeypatch):
    import time as _time
    monkeypatch.setattr(settings, "SETTINGS", {**settings.SETTINGS, "ops.campaign_hold_s": (1200, "")})
    finish, msgs = _camp_push(tmp_path, monkeypatch, {"a1": "c", "a2": "c"})
    finish("a1", push=False); finish("a1")
    assert len(msgs) == 1 and "a1 ok" in msgs[0]
    finish("a2", push=False)
    later = _time.time() + 1300
    monkeypatch.setattr(notify.time, "time", lambda: later - 1300 + 60)
    notify.completion_push(now=later - 1300 + 60)   # the re-fire lands inside the hold: the asker is told once
    assert len(msgs) == 1, msgs
    notify.completion_push(now=later)   # past the hold: the later notice carries the current totals
    assert len(msgs) == 2 and "a2 ok" in msgs[1] and "2 job(s)" in msgs[1], msgs


def test_deliver_retry_never_reposts_the_bus_row_nor_wakes_past_gave_up(tmp_path, monkeypatch):
    posts, wakes = [], []

    def post(summary, key, **kw):
        posts.append(kw.get("to")); return {"message_id": "msg-9"}

    def wake(session, summary, **kw):
        wakes.append((session, kw.get("no_bus_mirror"))); return False

    target = [{"who": "bob", "bus_to": "bob", "live_s": "bob-1221"}]
    done = {}
    for _ in range(3):
        notify.deliver("s", "k", target, done, 10.0, post=post, wake=wake)
    assert len(posts) == 1 and len(wakes) == 3 and all(m for _, m in wakes), (posts, wakes)
    notify.deliver("s", "k", target, done, 20.0, post=post, wake=wake)
    assert len(posts) == 1 and len(wakes) == 3, "a retry never reposts the bus row nor wakes again past gave_up"


def test_call_send_carries_no_bus_mirror_through():
    seen = {}

    def fn(to, msg, key=None, send_now=None, no_bus_mirror=False):
        seen.update(to=to, msg=msg, key=key, send_now=send_now, no_bus_mirror=no_bus_mirror); return True

    assert notify._call_send(fn, "ann", "m", key="k", send_now=True, no_bus_mirror=True)
    assert seen == {"to": "ann", "msg": "m", "key": "k", "send_now": True, "no_bus_mirror": True}


def test_mailbox_of_forwards_a_retired_seat_to_its_successor(tmp_path, monkeypatch):
    import json
    from swarm.core import config
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"retired": {"swarm-oldseat": "swarm-newseat"}}}))
    monkeypatch.setattr(config, "PATH", routing)
    monkeypatch.setattr(notify, "mailboxes", lambda: frozenset({"swarm-oldseat", "swarm-newseat"}))
    assert notify.mailbox_of("swarm-oldseat") == "swarm-newseat"
    assert notify.mailbox_of("swarm-newseat") == "swarm-newseat"
    t = notify._target("swarm-oldseat", {"swarm-newseat-1221"})
    assert t["who"] == "swarm-newseat" and t["bus_to"] == "swarm-newseat" and t["live_s"] == "swarm-newseat-1221"


def test_post_bus_forwards_a_retired_recipient_and_sender(tmp_path, monkeypatch):
    import json
    from swarm.core import config

    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"retired": {"swarm-oldseat": "swarm-newseat"}, "status": "swarm-oldseat"}}))
    monkeypatch.setattr(config, "PATH", routing)
    argv = []
    cp = notify.subprocess.CompletedProcess

    def fake_run(cmd, **kw):
        argv.append(list(cmd)); return cp(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(notify, "run_notice", fake_run)
    monkeypatch.setattr(notify, "BUS", pathlib.Path("/tmp/bus-cli.py"))
    notify.post_bus("s", "k", to="swarm-oldseat", sender="swarm-oldseat")
    flat = " ".join(str(x) for x in argv[-1])
    i = flat.index("--recipient"); assert flat[i:].split()[1] == "swarm-newseat"
    j = flat.index("--sender"); assert flat[j:].split()[1] == "swarm-newseat"


def test_loud_token_regexes_catch_punctuated_and_attached_tokens():
    import re
    for line in ("swarm job fx-1 dropped operator:xyz failed: retry",
                 "swarm job fx-1 ok detail=operator:xyz failed: once",
                 "campaign c done: 2 job(s)\nfx-1 ok lane=free operator:xyz failed: retry"):
        base = re.sub(r"(?i)\blog=\S*", "", line)
        assert notify.LOUD_RX.search(base), line
        assert notify.LOUD_CAMP_RX.search(base), line
    assert not notify.LOUD_CAMP_RX.search("swarm job fx-1 ok commits=1 sha=abc")
    assert notify.LOUD_CAMP_RX.search("campaign c done\nfx-1 ok detail failed: retry")
