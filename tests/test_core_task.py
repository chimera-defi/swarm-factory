"""Wave 1: the unified SQLite task and state store in src/swarm/core/task.py."""
import importlib.util
import pathlib
import sqlite3

REPO = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("core_task", REPO / "src" / "swarm" / "core" / "task.py")
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)


def cells(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_full_lifecycle(tmp_path):
    db = tmp_path / "telemetry.db"
    core.init_schema(sqlite3.connect(db))
    assert core.open_task(db, "t-1", project="proj", kind="build", ask="build it", owner="lane-a",
                          branch="lane/t-1-swarm", step="queued") is True
    row = core.get_task(db, "t-1")
    assert row["state"] == "open" and row["step"] == "queued"
    assert row["project"] == "proj" and row["kind"] == "build" and row["ask"] == "build it"
    assert row["owner"] == "lane-a" and row["branch"] == "lane/t-1-swarm"
    assert row["created"] and row["changed"]

    assert core.set_step(db, "t-1", "running", why="picked up", until="2099-01-01T00:00Z",
                         owner="lane-b") is True
    row = core.get_task(db, "t-1")
    assert row["step"] == "running" and row["why"] == "picked up"
    assert row["until"] == "2099-01-01T00:00Z" and row["owner"] == "lane-b"

    aid = core.record_attempt(db, "t-1", 1, lane="build", model="m", where_ran="local",
                              start="2026-12-23T10:00Z", end="2026-12-23T10:10Z",
                              result="ok", cause=None, receipt_path="out/t-1.log")
    assert cells(db, "SELECT task, number, lane, model FROM attempt WHERE id=?",
                 (aid,)) == [("t-1", 1, "build", "m")]

    assert core.land_task(db, "t-1", source_sha="src999", landed_sha="abc123") is True
    row = core.get_task(db, "t-1")
    assert row["state"] == "landed" and row["step"] == "merged"
    assert row["source_sha"] == "src999" and row["landed_sha"] == "abc123"
    core.set_step(db, "t-1", "failed", why="late job end")
    assert (core.get_task(db, "t-1")["state"], core.get_task(db, "t-1")["step"]) == ("landed", "merged"), "a late job end must not unland"

    assert core.archive_task(db, "t-1", why="superseded", replaced_by="t-2") is True
    row = core.get_task(db, "t-1")
    assert row["state"] == "landed" and row["step"] == "merged", "tidying the branch away must not hide that it landed"
    assert row["replaced_by"] == "t-2"
    core.open_task(db, "t-3", project="proj"); core.archive_task(db, "t-3", why="superseded")
    assert [r["id"] for r in core.find_tasks(db, project="proj", state="archived")] == ["t-3"]
    assert core.get_task(db, "t-3")["why"] == "superseded"
    assert core.find_tasks(db, project="proj", state="open") == []


def test_record_message_idempotent(tmp_path):
    db = tmp_path / "telemetry.db"
    assert core.record_message(db, "t-9", "operator", "digest", sent_at="2026-12-23T10:00Z") is True
    assert core.record_message(db, "t-9", "operator", "digest", sent_at="2026-12-23T11:00Z") is False
    assert cells(db, "SELECT task, recipient, kind, sent_at FROM message") == [("t-9", "operator", "digest", "2026-12-23T10:00Z")]
    assert core.record_message(db, "t-9", "operator", "nudge") is True


def test_coexists_with_telemetry_db(tmp_path):
    db = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE jobs(id INTEGER PRIMARY KEY, lane TEXT, ok INTEGER)")
    conn.execute("INSERT INTO jobs VALUES(1, 'build', 1)")
    conn.commit()
    conn.close()
    core.init_schema(sqlite3.connect(db))
    core.init_schema(sqlite3.connect(db))
    core.open_task(db, "x-1", project="p", ask="a")
    core.land_task(db, "x-1", source_sha="s", landed_sha="l")
    assert cells(db, "SELECT id, lane, ok FROM jobs") == [(1, "build", 1)]
    assert cells(db, "SELECT sql FROM sqlite_master WHERE name='jobs'")[0][0].startswith("CREATE TABLE jobs")
    assert cells(db, "SELECT count(*) FROM task") == [(1,)]


def test_an_open_task_without_a_brief_is_closed_and_a_lost_run_is_named(tmp_path):
    db = tmp_path / "telemetry.db"
    for tid, step in (("held", "queued"), ("busy", "running"), ("lost", "running"), ("dropped", "queued"), ("waits", "built")):
        core.open_task(db, tid, project="p"); core.set_step(db, tid, step)
    later = core.time.time() + 2 * 3600
    assert core.close_gone(db, ["held-retry"], quiet_min=60) == [], "a fresh row is left alone"
    assert core.close_gone(db, ["held-retry", "busy"], now=later) == ["lost"]
    assert {r["id"] for r in core.find_tasks(db, state="open")} == {"held", "busy", "waits"}
    assert core.get_task(db, "lost")["why"] == "the run left no result"


def test_a_groomed_brief_is_alive_while_its_batch_is(tmp_path):
    from swarm.core import state
    for place, tid in (("queue", "batch"), ("queue-duet", "duet"), ("taken", "busy"), ("queue-merged", "member"), ("queue-merged", "spent")):
        (tmp_path / place).mkdir(exist_ok=True); (tmp_path / place / f"{tid}.md").write_text("cwd: /x\n")
    (tmp_path / "queue-merged" / "INDEX.tsv").write_text("batch\tmember\tts\tby\nbatch\tmember\t-\tgroom\nold-batch\tspent\t-\tgroom\n")
    assert state.live_ids(tmp_path) == {"batch", "duet", "busy", "member"}


def test_telemetry_tick_names_a_job_that_ended_without_a_result(tmp_path, monkeypatch):
    import time, types
    from swarm.core import state, telemetry
    monkeypatch.setattr(state.importlib, "reload", lambda m: m)
    db = tmp_path / "telemetry.db"; core.open_task(db, "lost", project="p"); core.set_step(db, "lost", "running")
    con = sqlite3.connect(db); con.execute("UPDATE task SET changed='2000-01-01T00:00Z' WHERE id='lost'"); con.commit(); con.close()
    class C:
        def close(self): pass
    tm = types.SimpleNamespace(db_path=lambda root: db, ingest=lambda: 1, observe=lambda: None, ingest_failures=lambda: 0,
                               connect=lambda ro=True: C(), coverage_alarms=lambda con: {}, failures_report=lambda: "")
    flags = []
    env = types.SimpleNamespace(DRY=False, ROOT=tmp_path, sr=telemetry, tele=lambda: tm,
                                flag=lambda st, text: flags.append(text), scorecard=types.SimpleNamespace(write_stats=lambda root: None))
    state.telemetry_tick({"scorecard": time.time(), "failures_ts": time.time()}, env=env)
    assert flags == ["1 job(s) ended without a result: lost"]
    assert core.get_task(db, "lost")["state"] == "closed"
