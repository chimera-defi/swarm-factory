"""Wave 4: core/notify.notify_once helpers.

Run: python3 -m pytest tests/test_core_notify_scheduler.py -q"""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import swarm.core.notify as notify          # noqa: E402
import swarm.core.secrets as secrets        # noqa: E402


def test_notify_once_delivers_once_then_skips_duplicate(tmp_path):
    db = tmp_path / "t.db"
    calls = []

    def deliver(recipient, kind, text):
        calls.append((recipient, kind, text))
        return True

    assert notify.notify_once(db, "t-1", "operator", "digest", "hello", deliver_fn=deliver) is True
    assert calls == [("operator", "digest", "hello")]
    assert notify.notify_once(db, "t-1", "operator", "digest", "again", deliver_fn=deliver) is False
    assert len(calls) == 1
    assert notify.notify_once(db, "t-1", "operator", "nudge", "hi", deliver_fn=deliver) is True
    assert len(calls) == 2


def test_notify_once_not_marked_when_delivery_fails(tmp_path):
    db = tmp_path / "t.db"
    calls = []

    def returns_false(recipient, kind, text):
        calls.append(text)
        return False

    def raises(recipient, kind, text):
        calls.append(text)
        raise RuntimeError("send broke")

    def good(recipient, kind, text):
        calls.append(text)
        return True

    assert notify.notify_once(db, "t-2", "operator", "digest", "x", deliver_fn=returns_false) is False
    with pytest.raises(RuntimeError):
        notify.notify_once(db, "t-2", "operator", "digest", "x", deliver_fn=raises)
    assert notify.notify_once(db, "t-2", "operator", "digest", "x", deliver_fn=good) is True
    assert calls == ["x", "x", "x"]
    assert notify.notify_once(db, "t-2", "operator", "digest", "x", deliver_fn=good) is False
    assert len(calls) == 3


def test_notify_once_scrubs_secrets_before_delivery(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    monkeypatch.setenv("W4_NOTIFY_KEY", "sk-wave4-notify-secret")
    secrets.get("env:W4_NOTIFY_KEY")
    seen = []

    def deliver(recipient, kind, text):
        seen.append(text)
        return True

    notify.notify_once(db, "t-3", "operator", "digest", "token sk-wave4-notify-secret end", deliver_fn=deliver)
    assert "sk-wave4-notify-secret" not in seen[0] and "[redacted]" in seen[0]


def test_notify_helpers_load_save_git_crss_and_delivery(tmp_path):
    p = tmp_path / "seen.json"; cp = notify.subprocess.CompletedProcess
    assert notify.notify_load(p, {"empty": True}) == {"empty": True}
    notify.notify_save(p, {"a": {"bus": True}}, indent=1); assert notify.notify_load(p) == {"a": {"bus": True}} and not (tmp_path / "seen.json.tmp").exists()
    p.write_text("{broken"); assert notify.notify_load(p, {}) == {}
    assert notify.git(tmp_path, "rev-parse", "--is-inside-work-tree")[0] != 0 and notify.git(".", "rev-parse", "--is-inside-work-tree") == (0, "true")
    ok = lambda cmd, **kw: cp(cmd, 0, stdout='[{"name": "a"}, {"name": "b"}, {}]' if cmd[1] == "ls" else "", stderr="")
    names, data = notify.crss_live("crss", ok, timeout=7); assert names == {"a", "b"} and len(data) == 3 and notify.crss_send("crss", ok, "a", "hi", timeout=7)
    bad = lambda cmd, **kw: cp(cmd, 1, stdout="[]", stderr="")
    def timeout(cmd, **kw): raise notify.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    assert notify.crss_live("crss", bad) == (None, None) and not notify.crss_send("crss", bad, "a", "hi")
    assert notify.crss_live("crss", timeout) == (None, None) and not notify.crss_send("crss", timeout, "a", "hi")
    calls = []
    post = lambda summary, key, **kw: calls.append(("post", kw["to"])) or cp([], 1 if kw["to"] == "bob" else 0, stdout="", stderr="")
    wake = lambda session, summary: calls.append(("wake", session)) or False
    targets = [{"who": "alice", "bus_to": "alice", "live_s": None}, {"who": "bob", "bus_to": "bob", "live_s": "bob-1221"}]
    done = {}; assert notify.deliver("s", "k", targets, done, 10.0, post=post, wake=wake) is False
    assert done["alice"] == {"bus": True, "at": 10.0} and not done.get("bob")
    assert notify.sent(targets[0], done["alice"]) and not notify.sent(targets[1], done.get("bob", {}))
    assert notify.deliver("s", "k", targets, done, 20.0, post=post, wake=wake) is False and calls == [("post", "alice"), ("post", "bob"), ("post", "bob")]
    seen = {"j1": {"to": {"desk-a-1221": {"wake": True}, "alice": {"bus": True}}}}
    assert not notify.seen_told(seen, "j1", "desk-a", {"desk-a-1221"}, lambda who, live: None)
    assert notify.seen_told(seen, "j1", "desk-a-1221", {"desk-a-1221"}, lambda who, live: who)
    assert not notify.seen_told(seen, "j1", "nobody", {"desk-a-1221"}, lambda who, live: who)


def _ack_spy(monkeypatch, tmp_path, calls, rc=0):
    bus = tmp_path / "bin" / "coordination_bus_cli.py"
    monkeypatch.setattr(notify._config, "site_path", lambda key: bus if key == "bus" else None)
    monkeypatch.setattr(notify, "run_notice", lambda cmd, **kw: calls.append(cmd) or notify.subprocess.CompletedProcess(cmd, rc, stdout="{}", stderr=""))
    return bus


def test_deliver_acks_the_bus_row_only_after_a_successful_wake(tmp_path, monkeypatch):
    calls, posts, wakes = [], [], []
    bus = _ack_spy(monkeypatch, tmp_path, calls)

    def post(summary, key, **kw):
        posts.append(kw["to"])
        return notify.subprocess.CompletedProcess([], 0, stdout='{"message_id":"msg-1"}', stderr="")

    def wake(session, summary):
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
    wake = lambda session, summary: wakes.append(session) or True
    target = [{"who": "bob", "bus_to": "bob", "live_s": "bob-1221"}]
    done = {}
    assert notify.deliver("s", "k", target, done, 10.0, post=post, wake=wake) is True
    assert notify.deliver("s", "k", target, done, 20.0, post=post, wake=wake) is True
    assert posts == ["bob"] and wakes == ["bob-1221"] and len(calls) == 1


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
        "campaign": types.SimpleNamespace(brief_campaign=lambda tid, root: "camp-x", pending=lambda cid, root: [], members=lambda cid, root: ["c1", "c2"]),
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


@pytest.mark.parametrize("live, woken", [
    ([{"name": "ann-1221"}], ["ann-1221"]),
    ([{"name": "ann-1221", "state": "parked"}], []),
    ([{"name": "ann-desk"}, {"name": "ann-1221"}], []),
    ([{"name": "bob"}], []),   # the owner's session is finished
])
def test_nudge_wakes_only_a_working_owner_never_a_parked_finished_or_desk_session(tmp_path, monkeypatch, live, woken):
    monkeypatch.setattr(notify, "OWNER", {"ann": ["repo"]})
    monkeypatch.setattr(notify, "BASE_OWNERS", {"ann"})
    monkeypatch.setattr(notify, "DESK", {})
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


def test_sweep_line_flags_only_the_largest_day_on_day_rise(tmp_path, monkeypatch):
    import types
    import swarm.core.scheduler as scheduler
    from swarm.core.landing import archive

    def env_with(daily):
        st = {"exceptions": []}
        env = types.SimpleNamespace(ROOT=tmp_path, SWEEP_INTERVAL_S=0, SWEEP_WORK_CACHE_S=1, GIB=1, SWEEP_WORK_FLAG_BYTES=1,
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
