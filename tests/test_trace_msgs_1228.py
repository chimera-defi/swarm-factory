"""ASKS 1228 (msgs2): swarm trace ASK shows the ask's bus messages and sums cost per landing over every attempt and review."""
import contextlib
import io
import json
import sqlite3
import types

import pytest

import swarm.cli as cli
from swarm.addons import views
from swarm.core import telemetry as T


def _mkdb(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return T.connect(), tmp_path


def _job(con, rid, job, brief, ask, tokens_in=None, tokens_out=None, cost=None, kind="work", brief_type="build"):
    cols = ("id","job","lane","brief_id","kind","brief_type","repo","git_repo","queued","started","ended","ok","success","tokens_in","tokens_out","cost_usd","ask_id","landed")
    vals = (rid, job, "fw", brief, kind, brief_type, "wt", "swarm", "2026-12-28T09:00Z", "2026-12-28T09:01Z", "2026-12-28T09:02Z", 1, 1, tokens_in, tokens_out, cost, ask, 0)
    con.execute("INSERT INTO jobs (" + ",".join(cols) + ") VALUES (" + ",".join("?"*len(cols)) + ")", vals)


def _bus(tmp_path, monkeypatch, rows):
    db = tmp_path / "bus.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    con.executemany("INSERT INTO coordination_messages VALUES (?,?,?,?,?,?,?)", rows)
    con.commit(); con.close()
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(db))


def _trace(aid="1084", json=False):
    cli.cmd_trace(types.SimpleNamespace(id=aid, json=json))


def test_messages_line_shows_count_and_latest_three(tmp_path, monkeypatch, capsys):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    long_summary = "x" * 120
    _bus(tmp_path, monkeypatch, [
        (1, "orch", "job", "asks-1084", "ask", "first message", "2026-12-28T10:00:00Z"),
        (2, "job", "orch", "asks-1084", "reply", "second", "2026-12-28T10:01:00Z"),
        (3, "a", "b", "asks-1084", "note", long_summary, "2026-12-28T10:02:00Z"),
        (4, "c", "d", "asks-1084", "note", "fourth", "2026-12-28T10:03:00Z"),
        (5, "e", "f", "asks-900", "note", "other ask", "2026-12-28T10:04:00Z"),
        (6, "g", "h", "asks-1084", "note", "sixth", "2026-12-28T10:05:00Z"),
    ])
    _trace()
    out = capsys.readouterr().out
    line = [l for l in out.splitlines() if l.startswith("messages:")][0]
    assert line.startswith("messages: 5 bus messages: ")
    assert "10:05 g>h sixth" in line and "10:04 e>f fourth" not in line
    assert "10:03 c>d fourth" in line and "10:02 a>b " + long_summary[:80] in line
    assert line.endswith(long_summary[:80]) and "10:01 job>orch second" not in line
    assert "asks-900" not in line


def test_messages_all_rows_in_json(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    _bus(tmp_path, monkeypatch, [
        (2, "job", "orch", "asks-1084", "reply", "second", "2026-12-28T10:01:00Z"),
        (1, "orch", "job", "asks-1084", "ask", "first", "2026-12-28T10:00:00Z"),
    ])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        views.trace_view(T, "1084", root=root, as_json=True)
    data = json.loads(buf.getvalue())
    rows = data["messages"]
    assert [r["sequence"] for r in rows] == [1, 2]
    assert rows[0]["sender"] == "orch" and rows[0]["recipient"] == "job" and rows[0]["summary"] == "first"
    assert data["messages_missing"] is None


def test_missing_bus_db_says_so_instead_of_failing(tmp_path, monkeypatch, capsys):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    missing = tmp_path / "nope.sqlite"
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(missing))
    _trace()
    out = capsys.readouterr().out
    assert "no bus db" in out and str(missing) in out
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        views.trace_view(T, "1084", root=root, as_json=True)
    data = json.loads(buf.getvalue())
    assert data["messages"] is None and "no bus db" in (data["messages_missing"] or "")


def test_bus_db_without_the_table_says_so(tmp_path, monkeypatch, capsys):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    db = tmp_path / "empty.sqlite"
    sqlite3.connect(db).close()
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(db))
    _trace()
    out = capsys.readouterr().out
    assert "no bus messages" in out


def test_cost_per_landing_sums_every_attempt_and_review(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    merge = "feed" * 8
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084", tokens_in=800, tokens_out=200, cost=0.010)
    _job(con, "r2", "bf-1084-demo-retry", "bf-1084-demo", "1084", tokens_in=100, tokens_out=50, cost=0.002)
    _job(con, "v1", "rv-bf-1084-demo", "rv-bf-1084-demo", "1084", tokens_in=40, tokens_out=10, cost=0.002, kind="rv", brief_type="review")
    _job(con, "r3", "rb-swarm-bf-1084-demo", "rb-swarm-bf-1084-demo", "1084", tokens_in=10, tokens_out=5, cost=0.001)
    _job(con, "v2", "rv-rb-swarm-bf-1084-demo", "rv-rb-swarm-bf-1084-demo", "1084", tokens_in=1, tokens_out=1, cost=0.0005, kind="rv", brief_type="review")
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES (?,?,?,?,?,?,?,?,?)""", ("bf-1084-demo", "/repo/swarm/.git", "lane/bf-1084-demo-swarm", merge, "r1", "proof", "2026-12-28T10:30Z", "2026-12-28T10:31Z", None))
    con.commit()
    data = views.trace_data(con, 1084, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-1084-demo")
    assert row["cost_usd"] == pytest.approx(0.0155) and row["tokens"] == 1217
    assert row["unknown"] == 0
    lines = views.render_trace(data).splitlines()
    land = [l for l in lines if l.startswith("landing:")][0]
    assert "cost=$0.0155 tokens=1217" in land and "(0 unknown)" not in land


def test_cost_per_landing_shows_unknown_when_rows_lack_data(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    merge = "feed" * 8
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    _job(con, "r2", "bf-1084-demo-retry", "bf-1084-demo", "1084", tokens_in=100, tokens_out=50, cost=0.002)
    _job(con, "v1", "rv-bf-1084-demo", "rv-bf-1084-demo", "1084", tokens_in=40, tokens_out=10)
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES (?,?,?,?,?,?,?,?,?)""", ("bf-1084-demo", "/repo/swarm/.git", "lane/bf-1084-demo-swarm", merge, "r1", "proof", "2026-12-28T10:30Z", "2026-12-28T10:31Z", None))
    con.commit()
    data = views.trace_data(con, 1084, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-1084-demo")
    assert row["cost_usd"] == pytest.approx(0.002) and row["tokens"] == 200
    assert row["unknown"] == 1
    lines = views.render_trace(data).splitlines()
    land = [l for l in lines if l.startswith("landing:")][0]
    assert "cost=$0.002 tokens=200 (1 unknown)" in land


def test_bus_db_path_is_read_from_site_bus_config(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    bus = tmp_path / "install" / "bin" / "bus_tool.py"
    bus.parent.mkdir(parents=True)
    db = tmp_path / "install" / "state" / "state.sqlite"
    db.parent.mkdir(parents=True)
    b = sqlite3.connect(db)
    b.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    b.execute("INSERT INTO coordination_messages VALUES (1,'orch','job','asks-1084','ask','from config','2026-12-28T10:00:00Z')")
    b.commit(); b.close()
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}, "site": {"bus": str(bus)}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.delenv("AGENT_HOST_STATE_DB", raising=False)
    rows, latest, reason = views.bus_messages("1084")
    assert reason is None and [r["summary"] for r in rows] == ["from config"]
    assert latest[0]["summary"] == "from config"


def test_no_bus_configured_is_reported_not_guessed(tmp_path, monkeypatch):
    _mkdb(tmp_path, monkeypatch)
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.delenv("AGENT_HOST_STATE_DB", raising=False)
    rows, latest, reason = views.bus_messages("1084")
    assert rows is None and latest is None and "no bus configured" in reason
