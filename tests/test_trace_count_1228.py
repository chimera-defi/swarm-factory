"""ASKS 1228 trace count: merge-train replays inherit the ask they replay, and a landed replay credits the briefs whose work it contains."""
import datetime as dt
import json
import sqlite3

import pytest

from swarm.addons import views
from swarm.core import telemetry as T, telemetry_ingest as ingest


@pytest.fixture
def trace_db(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        yield con, tmp_path
    finally:
        con.close()


def _job(con, rid, job, *, brief_id, ended, ask=None, head=None, base=None, landed=0, kind="work", brief_type="build"):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,ended,ok,success,head_sha,base_sha,landed,ask_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", brief_id, kind, brief_type, ended, 1, 1, head, base, landed, ask))


def test_replay_jobs_inherit_the_ask_of_the_brief_they_replay(trace_db):
    con, root = trace_db
    _job(con, "o1", "bf-demo-1228", brief_id="bf-demo-1228", ended="2026-12-27T10:00Z", ask="1085")
    _job(con, "r1", "rb-swarm-bf-demo-1228", brief_id="rb-swarm-bf-demo-1228", ended="2026-12-27T11:00Z")
    _job(con, "v1", "rv-rb-swarm-bf-demo-1228", brief_id="rv-rb-swarm-bf-demo-1228", ended="2026-12-27T12:00Z", kind="rv", brief_type="review")
    con.commit()
    ingest._fill_trace(con, now=dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc), days=7)
    got = dict(con.execute("SELECT job, ask_id FROM jobs").fetchall())
    assert got["rb-swarm-bf-demo-1228"] == "1085"
    assert got["rv-rb-swarm-bf-demo-1228"] == "1085"


def test_replay_inherit_fills_existing_null_rows_outside_the_text(trace_db):
    con, root = trace_db
    _job(con, "o1", "bf-old-1228", brief_id="bf-old-1228", ended="2026-12-20T10:00Z", ask="1085")
    _job(con, "r1", "rb-swarm-bf-old-1228", brief_id="rb-swarm-bf-old-1228", ended="2026-12-21T10:00Z")
    con.commit()
    ingest._fill_trace(con, now=dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc), days=400)
    assert con.execute("SELECT ask_id FROM jobs WHERE job='rb-swarm-bf-old-1228'").fetchone()[0] == "1085"


def test_a_landed_replay_named_after_a_brief_credits_it(trace_db, tmp_path):
    con, root = trace_db
    merge = "feed" * 8
    _job(con, "o1", "bf-demo-1228", brief_id="bf-demo-1228", ended="2026-12-27T10:00Z", ask="1085", head="abcd" * 10, base="aaaa" * 10)
    _job(con, "r1", "rb-swarm-bf-demo-1228", brief_id="rb-swarm-bf-demo-1228", ended="2026-12-27T11:00Z", ask="1085")
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                ("rb-swarm-bf-demo-1228", "/repo/swarm/.git", "lane/rb-swarm-bf-demo-1228-swarm", merge, "r1", "proof", "2026-12-27T12:00Z", "2026-12-27T12:01Z", None))
    con.commit()
    data = views.trace_data(con, 1085, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-demo-1228")
    assert row["state"] == "landed" and row["merge_sha"] == merge
    assert data["totals"]["landed"] >= 1


def test_a_landed_replay_whose_brief_names_the_brief_credits_it(trace_db, tmp_path):
    con, root = trace_db
    merge = "cafe" * 8
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "rb-swarm-held-1228.md").write_text("Replay the held stack (bf-slice-a-1228, bf-slice-b-1228) onto main as one commit.\n")
    for b in ("bf-slice-a-1228", "bf-slice-b-1228"):
        _job(con, "j-" + b, b, brief_id=b, ended="2026-12-27T10:00Z", ask="1085", head="ab" * 10 + b[:4], base="aa" * 10)
    _job(con, "r1", "rb-swarm-held-1228", brief_id="rb-swarm-held-1228", ended="2026-12-27T11:00Z", ask="1085")
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                ("rb-swarm-held-1228", "/repo/swarm/.git", "lane/rb-swarm-held-1228-swarm", merge, "r1", "proof", "2026-12-27T12:00Z", "2026-12-27T12:01Z", None))
    con.commit()
    data = views.trace_data(con, 1085, root=root)
    for b in ("bf-slice-a-1228", "bf-slice-b-1228"):
        row = next(r for r in data["landing"] if r["brief_id"] == b)
        assert row["state"] == "landed", b


def test_ingest_fill_trace_does_not_hold_the_write_lock_while_reading_briefs(trace_db, monkeypatch):
    con, root = trace_db
    _job(con, "o1", "bf-hold-1228", brief_id="bf-hold-1228", ended="2026-12-27T10:00Z")
    con.commit()
    (root / "done").mkdir()
    (root / "done" / "bf-hold-1228.md").write_text("cwd: /w/foo\nlane: any\nby: swarm\nASKS 1228 Do it.\n")
    reads = []
    original = T.brief_text_at
    def read_while_writing(path, job):
        other = sqlite3.connect(path / "telemetry.db", timeout=0.05)
        try:
            other.execute("INSERT INTO tune (ts, lane, old, new, reason) VALUES ('t',?,'a','b','r')", (f"l{len(reads)}",))
            other.commit()
        finally:
            other.close()
        reads.append(job)
        return original(path, job)
    monkeypatch.setattr(T, "brief_text_at", read_while_writing)
    ingest._fill_trace(con, now=dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc), days=7)
    assert reads and len(con.execute("SELECT * FROM tune").fetchall()) == len(reads)
    assert con.execute("SELECT repo FROM jobs WHERE job='bf-hold-1228'").fetchone()[0] == "foo"
