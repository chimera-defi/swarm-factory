"""A row is never after a job that passed: a no-change, no-op or probe ending passed nothing."""
import json
from types import SimpleNamespace

from swarm.core import refill

NOW = 1798290000


def cells(rid, owed="us", state="OPEN", check=""):
    return " | ".join([rid, "12-26", f"words of {rid}", "owner-a", owed, state, "", check])


def env_for(tmp_path, added, status):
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
                           status_rows=lambda h: status),
        queued_count=lambda supply=True: 0, load1=lambda: 1.0,
        read=lambda p: p.read_text() if p.exists() else "",
        jload=lambda p, d: json.loads(state["refill.json"]) if "refill.json" in state else d,
        put=state.__setitem__,
        live_sessions=lambda: {"owner-a"}, unowned_names=lambda: set(),
        open_rows=lambda: iter(rows),
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        wake=lambda who, msg: woke.append(who) or True,
        base=lambda t: t.removesuffix("-cont"),
        drop_rows=lambda: [],
        requeue_rows=lambda rs: [],
    )


def test_a_no_change_probe_is_not_repeated(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "refill-1-1228", "ok", "no-change commits=0"]])
    line = refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-1-")], added   # another read-only check would only repeat the no-change probe
    assert "probe no-change" in line


def test_a_noop_job_passed_nothing(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "bf-1-1228", "noop", "no-change"]])
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], added


def test_an_ok_without_change_passed_nothing(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "bf-1-1228", "ok", "commits=0 sha=-"]])
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], added


def test_a_review_passed_nothing_for_the_row(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "rv-bf-1-1228", "ok", "no-change"]])
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], added


def test_a_job_that_really_passed_requeues_the_unproven_remaining_part(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "bf-1-1228", "ok", "commits=1 sha=abc"]])
    line = refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], line   # no receipt proves the whole ask done: check what is left


def test_a_passed_job_with_a_close_receipt_is_not_requeued(tmp_path):
    added = []
    env = env_for(tmp_path, added, [["t", "x", "bf-1-1228", "ok", "commits=1 sha=abc"]])
    env.LEDGER.mkdir(parents=True)
    (env.LEDGER / "refill").mkdir()
    (env.LEDGER / "refill" / "1.md").write_text("CLOSE: sha:abc1234\n")
    line = refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-1-")], line
    assert "1 receipt" in line, line


def test_a_row_changed_after_a_no_change_probe_is_checked_again(tmp_path):
    import os, time
    stamp = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(NOW - 3600))
    status = [["05:43Z", "x", "refill-1-1228", "ok", "no-change commits=0", stamp]]
    added = []
    env = env_for(tmp_path / "changed", added, status)
    env.LEDGER.mkdir(parents=True)
    (env.LEDGER / "FLEET_TASKS.md").write_text("row 1 changed\n")
    os.utime(env.LEDGER / "FLEET_TASKS.md", (NOW - 60, NOW - 60))
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], added
    added2 = []
    env2 = env_for(tmp_path / "same", added2, status)
    env2.LEDGER.mkdir(parents=True)
    (env2.LEDGER / "FLEET_TASKS.md").write_text("row 1 unchanged\n")
    os.utime(env2.LEDGER / "FLEET_TASKS.md", (NOW - 7200, NOW - 7200))
    refill.run(env=env2, now=NOW)
    assert not [b for b, _ in added2 if b.startswith("refill-1-")], added2
