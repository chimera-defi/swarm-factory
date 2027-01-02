"""core/refill: held is not empty, blocked or worked rows stay out, tries are capped, rows queue."""
import calendar
import json
from types import SimpleNamespace

from swarm.core import refill

NOW = 1798290000   # 12-26 13:00Z


def cells(rid, owed="us", state="OPEN", check=""):
    return " | ".join([rid, "12-26", f"words of {rid}", "owner-a", owed, state, "", check])


def test_a_load_held_queue_is_not_empty():
    assert refill.need(37, 4, 30, 47.0, 18)[0] is False
    assert "held, not empty" in refill.need(37, 4, 30, 47.0, 18)[1]
    assert refill.need(1, 4, 30, 47.0, 18)[0] is True
    assert refill.need(40, 4, 30, 2.0, 18)[0] is True   # idle slots, nothing holding the host
    assert refill.need(60, 0, 30, 2.0, 18)[0] is False
    assert refill.need(40, 25, 30, 2.0, 18)[0] is False


def test_parked_rows():
    why = lambda **kw: refill.parked(cells("1", **kw).split(" | "), NOW)
    assert why() == ""
    assert why(owed="operator: new key") == "operator"
    assert why(state="OPEN: HOLD 12-21") == "parked"
    assert why(check="12-29 09:05 -03") == ""
    assert why(check="01-20 09:05 -03") == "deferred"
    assert why(check="12-26 12:00 -03") == ""


def env_for(tmp_path, added, queued=0):
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "taken" / "asknext-2.md").write_text("cwd: /l\nlane: any\ncampaign: 2\n")
    (root / "DUE.tsv").write_text("*\tboss\trule-3\ttrue\n")
    rows = [(r, f"words of {r}", "", cells(r, owed="op" if r == "4" else "us")) for r in ("1", "2", "3", "4")]
    state, woke = {}, []
    return SimpleNamespace(
        ROOT=root, LEDGER=tmp_path / "ledger", DRY=False, woke=woke, state=state,
        sw=SimpleNamespace(load=lambda: {"schedule": {"total": 30, "load_stop": 18}, "refill": {"enabled": True}},
                           status_rows=lambda h: [["t", "x", "asknext-3", "ok", ""]]),
        queued_count=lambda supply=True: queued + (40 if supply else 0), load1=lambda: 1.0,
        read=lambda p: p.read_text() if p.exists() else "",
        jload=lambda p, d: json.loads(state["refill.json"]) if "refill.json" in state else d,
        put=state.__setitem__,
        live_sessions=lambda: {"owner-a"}, unowned_names=lambda: set(),
        open_rows=lambda: iter(rows),
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        wake=lambda who, msg: woke.append(who) or True,
        base=lambda t: t.removesuffix("-cont"),
        drop_rows=lambda: [{"brief": "lost-job", "disposition": "needs-requeue"}, {"brief": "asknext-3", "disposition": "needs-requeue"}],
        requeue_rows=lambda rs: [(r["brief"], "queued", f"{r['brief']}-cont on any") for r in rs],
    )


def test_row_report_reference_passes_intake(tmp_path):
    from swarm.core import brief
    env = SimpleNamespace(LEDGER=tmp_path)
    text = refill.brief(env, "7", f"Check `{brief.PRIV_REPORT.name}/old.md`", "owner-a", "1227")
    assert brief.problems(text) == []
    assert f"Write {refill.reports(env)}/7.md," in text
    assert '"NEXT: <one concrete step, owner>"' in text and '"OPERATOR: <exact step>"' in text and '"CLOSE: <receipt' in text
    assert "check whether an owner or desk already owns the step" in text


def test_a_row_brief_carries_its_row_text_and_is_box_eligible(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    row = cells("7", check="next: check the branch")
    env.open_rows = lambda: iter([("7", "words of 7", "next: check the branch", row)])
    refill.run(env=env, now=NOW)
    bid, text = next((b, t) for b, t in added if b.startswith("refill-7-"))
    assert row in text and "Read the line starting" not in text
    assert "\nwhere: host\n" not in text   # row text travels in the brief: a box needs no live ASKS file


def test_a_row_whose_next_step_needs_host_files_keeps_where_host(tmp_path, monkeypatch):
    added = []
    env = env_for(tmp_path, added)
    row = cells("7", check="next: update ~/notes.md")
    env.open_rows = lambda: iter([("7", "words of 7", "next: update ~/notes.md", row)])
    refill.run(env=env, now=NOW)
    _bid, text = next((b, t) for b, t in added if b.startswith("refill-7-"))
    assert "\nwhere: host\n" in text and row in text


def test_an_existing_report_is_cleared_for_the_next_check(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    env.LEDGER.mkdir(parents=True)
    old = env.LEDGER / "refill" / "1.md"
    old.parent.mkdir()
    old.write_text("NEXT: owner-a — recheck tomorrow\n")
    env.sw.status_rows = lambda h: []
    env.open_rows = lambda: iter([("1", "words of 1", "", cells("1"))])
    env.state["refill.json"] = json.dumps({"rows": {"1": {"n": refill.MAX_TRIES, "ts": NOW - 7 * 3600, "id": "refill-1-x", "text": "words of 1"}}})
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")]
    assert not old.exists()   # the box writes a new file it can bring back to this path


def test_row_report_output_is_under_cwd(tmp_path, configure):
    from swarm.core import brief
    configure({"site.priv_reports": "/srv/agents/.swarm/priv_reports"})
    ledger = tmp_path / "ledger"; ledger.mkdir()
    env = SimpleNamespace(LEDGER=ledger)
    text = refill.brief(env, "7", "words", "owner-a", "1227")
    out = ledger / "refill" / "7.md"
    assert f"output: {out}\n" in text and f"Write {out}," in text
    assert brief.problems(text) == []


def test_run_queues_only_free_rows_once(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    line = refill.run(env=env, now=NOW)
    ids = [b for b, _ in added]
    assert sorted(i.split("-")[1] for i in ids) == ["1", "3", "unlanded"], line   # 2 live, 3 passed without receipt requeues, 4 operator
    assert "by: owner-a" in added[0][1] and "privacy: private" in added[0][1]
    rows_only = [text for bid, text in added if not bid.startswith("refill-unlanded-")]
    assert all("\nwhere: host\n" not in text for text in rows_only)   # a box reads the row from the brief
    assert any("\nwhere: host\n" in text for bid, text in added if bid.startswith("refill-unlanded-"))   # host ledgers and git stay pinned
    assert '1 | 12-26 | words of 1 | owner-a | us | OPEN |  |' in rows_only[0]
    assert env.woke == [] and "lost-job-cont" in line and "asknext-3-cont" not in line
    added.clear()
    line = refill.run(env=env, now=NOW + 1200)
    assert added == [] and "leftovers 0" in line, line   # tried within 6 h
    for n in range(1, 5):
        env.open_rows = lambda n=n: iter([(r, f"words of {r} v{n}" if r == "1" else f"words of {r}", "",
                                           cells(r, owed="op" if r == "4" else "us")) for r in ("1", "2", "3", "4")])
        refill.run(env=env, now=NOW + n * 7 * 3600)
    assert json.loads(env.state["refill.json"])["rows"]["1"]["n"] == refill.MAX_TRIES


def test_a_checked_unchanged_row_waits_for_a_change_or_its_dated_check(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    row = lambda words, check="12-31 09:00": [("1", words, "", cells("1", check=check))]
    env.open_rows = lambda: iter(row("same ask"))
    refill.run(env=env, now=NOW)
    assert len([b for b, _ in added if b.startswith("refill-1-")]) == 1
    added.clear()
    refill.run(env=env, now=NOW + 7 * 3600)
    assert not [b for b, _ in added if b.startswith("refill-1-")]   # checked, same text, next check still future
    env.open_rows = lambda: iter(row("same ask changed"))
    refill.run(env=env, now=NOW + 8 * 3600)
    assert len([b for b, _ in added if b.startswith("refill-1-")]) == 1   # text changed -> queued again
    added.clear()
    env.open_rows = lambda: iter(row("same ask changed", check="12-26 12:00"))
    refill.run(env=env, now=NOW + 16 * 3600)
    assert len([b for b, _ in added if b.startswith("refill-1-")]) == 1   # dated next check came due


def test_refill_still_queues_never_checked_and_changed_rows(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    env.open_rows = lambda: iter([("5", "same", "", cells("5")), ("6", "same", "", cells("6"))])
    refill.run(env=env, now=NOW)
    assert sorted(b.split("-")[1] for b, _ in added if b.startswith("refill-") and b.split("-")[1].isdigit()) == ["5", "6"]
    added.clear()
    env.open_rows = lambda: iter([("5", "same", "", cells("5")), ("6", "changed", "", cells("6")), ("7", "new", "", cells("7"))])
    refill.run(env=env, now=NOW + 7 * 3600)
    assert sorted(b.split("-")[1] for b, _ in added if b.startswith("refill-") and b.split("-")[1].isdigit()) == ["6", "7"]


def test_an_installation_that_did_not_ask_for_it_gets_no_briefs(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    env.sw.load = lambda: {"schedule": {"total": 30}}
    assert refill.run(env=env, now=NOW) == "" and added == [] and not env.woke


def test_run_adds_nothing_to_a_held_queue(tmp_path):
    added = []
    env = env_for(tmp_path, added, queued=37)
    env.load1 = lambda: 47.0
    assert refill.run(env=env, now=NOW).startswith("held, not empty") and added == []


def test_a_passed_check_review_or_no_work_job_does_not_poison_an_open_row(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    rows = [(str(i), f"words {i}", "", cells(str(i))) for i in range(6, 11)]
    env.open_rows = lambda: iter(rows)
    (env.ROOT / "done" / "rv-7-x.md").write_text("cwd: /l\nlane: any\ncampaign: asks 7\n")
    env.sw.status_rows = lambda h: [
        ["t", "x", "refill-6-12261226", "ok", ""],
        ["t", "x", "rv-7-x", "ok", "review ok"],
        ["t", "x", "asks8-noop", "noop", ""],
        ["t", "x", "asks9-ok", "ok", "commits=0 sha="],
        ["t", "x", "asks10-work", "ok", "commits=1 sha=a"],
    ]
    line = refill.run(env=env, now=NOW)
    ids = [b for b, _ in added if b.startswith("refill-") and b.split("-")[1].isdigit()]
    queued = sorted(i.split("-")[1] for i in ids)
    assert queued == sorted(list("6789") + ["10"]), line
    assert "passed job" not in line and "refill-10-" in " ".join(ids), line   # a passed job without a receipt requeues the remaining part


def test_a_row_naming_unowned_code_anywhere_is_skipped(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    env.unowned_names = lambda: {"old-repo"}
    env.repo_of = lambda text: None
    env.open_rows = lambda: iter([("7", "a title", "", cells("7") + " | next: ~/workspace/old-repo/tests/t.py")])
    refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-7-")]


def test_requeue_refuses_unowned_code(swarm_stack, monkeypatch, tmp_path):
    from conftest import lane
    o = swarm_stack({"free": lane()}, repos={"unowned": ["old-repo"]}).load("swarm.ops_loop")
    env, seen = o.refill_env(), []
    monkeypatch.setattr(o._requeue, "requeue_needs", lambda rows, **kw: seen.append(kw["add"]) or [])
    env.requeue_rows([])
    brief = tmp_path / "x.md"
    brief.write_text("cwd: /w/old-repo\nlane: codex\ntask\n")
    assert seen[0](o.ROOT, brief, "x-cont") == (1, "unowned repo")


def test_unlanded_day_is_done_only_with_its_report(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    start = calendar.timegm((2026, 12, 26, 0, 0, 0))
    step = 6 * 3600 + 60
    unlanded = lambda: [b for b, _ in added if b.startswith("refill-unlanded-")]
    refill.run(env=env, now=start)
    assert len(unlanded()) == 1
    added.clear()
    live = env.ROOT / "taken" / "refill-unlanded-live.md"
    live.write_text("x")
    refill.run(env=env, now=start + 60)
    assert unlanded() == []   # first one still queued or running
    live.unlink()
    for n in range(1, 3):
        refill.run(env=env, now=start + n * step)
        assert len(unlanded()) == 1
        added.clear()
    refill.run(env=env, now=start + 3 * step)
    assert unlanded() == []   # at most 3 tries a day with no report
    (env.ROOT / "unlanded-20261226.md").write_text("done\n")
    nxt = calendar.timegm((2026, 12, 27, 1, 0, 0))
    refill.run(env=env, now=nxt)
    assert len(unlanded()) == 1   # next day queues; the old report is not for it
    added.clear()
    (env.ROOT / "unlanded-20261227.md").write_text("done\n")
    refill.run(env=env, now=nxt + 7 * 3600)
    assert unlanded() == []   # report exists -> day done


def test_the_tune_pass_refills_a_queue_under_its_floor_between_long_ticks(tmp_path, monkeypatch):
    """The 5-min tune pass runs refill (not only its full pass), so a queue that drains to 1 refills
    within minutes; a pass that queued nothing stays silent (the 30-min pass logs every line)."""
    from swarm import ops_loop
    from swarm.core import allocator

    quiet = lambda st: ""
    logged = []
    env = SimpleNamespace(
        ROOT=tmp_path, jload=lambda p, d: d, put=lambda *a: None,
        queue_wait_min=lambda: 0, guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: logged.append((name, line)),
        paid_guard=quiet, heartbeat=quiet, provider_park=quiet, lift_holds=quiet, rebalance=quiet,
        refill_tune=ops_loop.refill_tune)

    monkeypatch.setattr(ops_loop, "refill", lambda st: "queue 1/10, running 9/30, load 2; rows 1: refill-1-0101; leftovers 0: -; unlanded -; skipped none")
    allocator.tune(env=env)
    assert [line for name, line in logged if name == "refill_tune"] and "rows 1:" in logged[-1][1], logged

    logged.clear()
    monkeypatch.setattr(ops_loop, "refill", lambda st: "full: queue 10/10, running 9/30, load 2")
    allocator.tune(env=env)
    assert logged == [], logged

    logged.clear()
    monkeypatch.setattr(ops_loop, "refill", lambda st: "queue 1/10, running 9/30, load 2; rows 0: -; leftovers 0: -; unlanded -; skipped 3 probe no-change")
    allocator.tune(env=env)
    assert logged == [], logged   # rows ran out before the floor (all skipped): the tune pass stays silent; the 30-min pass logs the skip counts

    for receipt in ("queue 1/10, running 9/30, load 2; rows 0: -; leftovers 1: refill-drop-1; unlanded -; skipped none",
                    "queue 1/10, running 9/30, load 2; rows 0: -; leftovers 0: -; unlanded refill-unlanded-20261229; skipped none",
                    "queue 1/10, running 9/30, load 2; rows 0: -"):   # last one drifted from refill.run's receipt: fail open and log it
        logged.clear()
        monkeypatch.setattr(ops_loop, "refill", lambda st, r=receipt: r)
        allocator.tune(env=env)
        assert [line for name, line in logged if name == "refill_tune"] and logged[-1][1] == receipt, logged


def test_unlanded_output_is_under_cwd(tmp_path):
    from swarm.core import brief
    added = []
    env = env_for(tmp_path, added)
    root = tmp_path / "swarm"   # a cwd path with no /root, /home, ... segment host-path scanning splits on
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    env.ROOT = root
    start = calendar.timegm((2026, 12, 26, 0, 0, 0))
    refill.run(env=env, now=start)
    _bid, text = next((b, t) for b, t in added if b.startswith("refill-unlanded-"))
    out = root / "unlanded-20261226.md"
    assert f"cwd: {root}\n" in text
    assert f"output: {out}\n" in text            # the reader finds it through the brief's output line
    assert brief.problems(text) == []            # output under cwd -> no cwd_missing bounce


def test_an_unmerged_job_holds_the_loop_for_a_day_only(tmp_path):
    from swarm.core import queue
    # the ledger's own row shape: time-only first cell, the dated stamp last
    old = ["05:43Z", "fireworks", "bf-7-x", "ok", "commits=1 sha=a", "2026-12-25T05:43Z"]
    env = SimpleNamespace(ROOT=tmp_path, landed_file=lambda r: r / "landed.txt", read=lambda p: "",
                          sw=SimpleNamespace(status_rows=lambda h: [old]))
    now = calendar.timegm((2026, 12, 26, 15, 0, 0))
    assert queue.loop_outcome({}, ["bf-7-x"], now, env=env) == ("empty", None)
    assert queue.loop_outcome({}, ["bf-7-x"], now - 86400, env=env) == ("pending", None)


def test_rows_scans_the_status_ledger_once_for_the_whole_pass(tmp_path):
    """probe_nochange used to re-read the status ledger once per open ask row: now one scan per pass."""
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "DUE.tsv").write_text("*\tboss\trule-3\ttrue\n")
    calls = 0

    def status_rows(hours=2, since_restart=False):
        nonlocal calls
        calls += 1
        return []

    def cells(rid):
        return " | ".join([rid, "12-26", f"words of {rid}", "owner-a", "us", "OPEN", "", ""])

    env = SimpleNamespace(
        ROOT=root, LEDGER=root, DRY=False, state={},
        sw=SimpleNamespace(load=lambda: {"schedule": {"total": 30}}, status_rows=status_rows),
        queued_count=lambda supply=True: 0, load1=lambda: 1.0,
        read=lambda p: p.read_text() if p.exists() else "",
        jload=lambda p, d: {},
        live_sessions=lambda: set(), unowned_names=lambda: set(),
        repo_of=lambda text: None,
        open_rows=lambda: iter([(str(i), f"words {i}", "", cells(str(i))) for i in range(1, 31)]),
        add_brief=lambda bid, text: None,
    )
    st, busy = {}, (set(), set(), set(), set(), set())
    refill.rows(env, st, NOW, busy, "stamp")
    assert calls == 1, calls   # one status scan for all 30 open rows, not 30
