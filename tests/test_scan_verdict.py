"""A scan's written VERDICT sits in its log; live ingest must read it, as it does for reviews."""
import datetime as dt

from swarm.core import telemetry as T


def _outcome(tmp_path, monkeypatch, log):
    for n in ("done", "taken", "queue", "out", "work"): (tmp_path / n).mkdir(exist_ok=True)
    (tmp_path / "done" / "s1.md").write_text("cwd: /w/repo\nlane: any\nScan the logs and report.\n")
    (tmp_path / "out" / "s1.free.log").write_text(log)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    return T.outcome("s1", "free", "ok", "", now, now, [])


def test_scan_verdict_in_log_counts_as_success(tmp_path, monkeypatch):
    o = _outcome(tmp_path, monkeypatch, "read 3 files\nVERDICT: two findings\n")
    assert o["btype"] == "scan" and o["success"] == 1, o


def test_scan_without_verdict_is_still_unsuccessful(tmp_path, monkeypatch):
    assert _outcome(tmp_path, monkeypatch, "read 3 files\n")["success"] == 0


def test_backfill_reads_the_scan_log_too(tmp_path, monkeypatch):
    import sqlite3
    for n in ("done", "taken", "queue", "out"): (tmp_path / n).mkdir()
    (tmp_path / "out" / "s1.free.log").write_text("VERDICT: two findings\n")
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id, job, lane, kind, brief_type, ok, fail_cause, success)")
    con.execute("INSERT INTO jobs VALUES (1, 's1', 'free', 'work', 'scan', 1, NULL, NULL)")
    from swarm.core import telemetry_ingest as I
    I._backfill_success(con)
    assert con.execute("SELECT success FROM jobs").fetchone()[0] == 1
