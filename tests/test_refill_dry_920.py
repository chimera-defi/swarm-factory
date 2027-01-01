"""ASKS 920: rows with a NEXT verdict or a finished job return after the cool-off; receipts and operator verdicts skip."""
import json
from types import SimpleNamespace

from swarm.core import refill

NOW = 1798290000


def cells(rid, owed="us", state="OPEN", check=""):
    return " | ".join([rid, "12-26", f"words of {rid}", "owner-a", owed, state, "", check])


def env_for(tmp_path, added, status=()):
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "DUE.tsv").write_text("*\tboss\trule-3\ttrue\n")
    rows = [(r, f"words of {r}", "", cells(r)) for r in ("1", "2")]
    state = {}

    def put(name, text):
        state[name] = text

    def jload(path, default):
        return json.loads(state["refill.json"]) if "refill.json" in state else default

    return SimpleNamespace(
        ROOT=root, LEDGER=tmp_path / "ledger", DRY=False, state=state, put=put, jload=jload,
        sw=SimpleNamespace(load=lambda: {"schedule": {"total": 30, "load_stop": 18}, "refill": {"enabled": True}},
                           status_rows=lambda h: list(status)),
        queued_count=lambda supply=True: 0, load1=lambda: 1.0,
        read=lambda p: p.read_text() if p.exists() else "",
        live_sessions=lambda: {"owner-a"}, unowned_names=lambda: set(),
        open_rows=lambda: iter(rows),
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        base=lambda t: t.removesuffix("-cont"),
        drop_rows=lambda: [], requeue_rows=lambda rs: [],
    )


def book(env, n, rid="1", ts=NOW - 7 * 3600):
    env.state["refill.json"] = json.dumps({"rows": {rid: {"n": n, "ts": ts, "id": f"refill-{rid}-x", "text": f"words of {rid}"}}})


def report(env, rid, text):
    (env.LEDGER / "refill").mkdir(parents=True, exist_ok=True)
    (env.LEDGER / "refill" / f"{rid}.md").write_text(text)


def test_a_next_verdict_row_returns_after_the_cool_off_at_max_tries(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    book(env, refill.MAX_TRIES)
    report(env, "1", "NEXT: owner-a — recheck tomorrow\nVERDICT: OPEN\n")
    refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], added

    added.clear()
    env = env_for(tmp_path / "cool", added)
    book(env, 1, ts=NOW - 60)
    report(env, "1", "NEXT: owner-a — recheck tomorrow\n")
    assert "1 tried" in refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-1-")], added


def test_a_finished_job_row_returns_after_the_cool_off(tmp_path):
    added = []
    env = env_for(tmp_path, added, status=[["t", "x", "refill-1-x", "ok", ""]])
    book(env, refill.MAX_TRIES)
    line = refill.run(env=env, now=NOW)
    assert [b for b, _ in added if b.startswith("refill-1-")], line


def test_a_receipt_from_the_rows_own_refill_job_is_a_receipt_skip(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    book(env, 1)
    report(env, "1", "CLOSE: merge:abc1234\nNEXT: owner-a — close the ask\n")
    line = refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-1-")], line
    assert "1 receipt" in line, line


def test_an_operator_verdict_is_an_operator_skip(tmp_path):
    added = []
    env = env_for(tmp_path, added)
    book(env, 1)
    report(env, "1", "OPERATOR: sign in and reply\nVERDICT: OPEN\n")
    line = refill.run(env=env, now=NOW)
    assert not [b for b, _ in added if b.startswith("refill-1-")], line
    assert "1 operator" in line, line


def test_the_tune_pass_skips_the_review_scan_while_the_tick_refill_runs_it(tmp_path, monkeypatch):
    from swarm import ops_loop
    seen = []
    monkeypatch.setattr(ops_loop, "refill_env", lambda: None)
    monkeypatch.setattr(ops_loop._refill, "run", lambda **kw: seen.append(kw["with_reviews"]) or
                        "queue 1/10, running 2/45, load 2; rows 1: refill-1-x; leftovers 0: -; unlanded -; skipped none; reviews 1")
    assert ops_loop.refill({}) and seen == [True]
    assert ops_loop.refill_tune({}) and seen == [True, False]
    assert ops_loop._TUNE_REFILL is False
