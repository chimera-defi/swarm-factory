import sqlite3

from swarm.core import telemetry_ingest as ti


def test_fill_drop_reasons_reads_jobs_once(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, brief_id TEXT, drop_reason TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?)", [("1", "a", "a", None), ("2", "b-retry", "b", None), ("3", "c", "c", "old")])
    (tmp_path / "dropped.tsv").write_text("lane/a-swarm\tstale\nb\tsuperseded\nc\tlanded elsewhere\n" + "".join(f"x{i}\tgone\n" for i in range(50)))
    seen = []
    con.set_trace_callback(seen.append)
    assert ti.fill_drop_reasons(con, tmp_path) == 3
    assert con.execute("SELECT drop_reason FROM jobs ORDER BY id").fetchall() == [("stale",), ("superseded",), (None,)]
    assert len([s for s in seen if s.lstrip().startswith("SELECT id, job, brief_id")]) == 1
    seen.clear()
    assert ti.fill_drop_reasons(con, tmp_path) == 0
    assert not [s for s in seen if s.startswith("UPDATE")]
