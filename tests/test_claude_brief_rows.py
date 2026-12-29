"""ASKS 828: per-brief Claude turn attribution, not just a day-level ratio."""
import datetime as dt
import json

from swarm.addons import reports as R
from swarm.core import telemetry as T


def _usage(ts, mid, inp=10, out=20):
    return json.dumps({"type": "assistant", "timestamp": ts, "sessionId": "s1",
                       "message": {"id": mid, "role": "assistant", "model": "claude-sonnet-4-6",
                                   "usage": {"input_tokens": inp, "output_tokens": out}}})


def test_claude_brief_rows_attributes_turns_to_the_landed_brief(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, brief_id, started, ended, landed) VALUES ('j1','b1','fw','b1',?,?,1)",
                ("2026-12-28T10:00Z", "2026-12-28T10:30Z"))
    con.execute("INSERT INTO lands (brief_id, ts, job_row_id) VALUES ('b1','2026-12-28T10:20Z','j1')")
    con.commit(); con.close()
    projects = tmp_path / "projects"; proj = projects / "-w-b1"; proj.mkdir(parents=True)
    (proj / "s1.jsonl").write_text("\n".join([
        _usage("2026-12-28T10:05:00Z", "m1", 100, 40),
        _usage("2026-12-28T10:06:00Z", "m2", 200, 60),
        _usage("2026-12-28T10:06:00Z", "m2", 200, 60),   # duplicate message id: one turn
    ]) + "\n")
    rows = R.claude_brief_rows(root=tmp_path, now=dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc),
                               days=4, tele=T, projects=projects)
    assert len(rows) == 1
    r = rows[0]
    assert r["day"] == "2026-12-28" and r["briefs_landed"] == 1 and r["claude_briefs"] == 1
    assert r["claude_msgs"] == 2 and r["turns_per_landed"] == 2
    assert r["fresh_in"] == 300 and r["fresh_in_per_landed"] == 300 and r["out_per_landed"] == 100


def test_claude_brief_rows_counts_a_brief_without_a_transcript_as_landed_only(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, brief_id, started, ended, landed) VALUES ('j2','b2','fw','b2',?,?,1)",
                ("2026-12-28T10:00Z", "2026-12-28T10:30Z"))
    con.execute("INSERT INTO lands (brief_id, ts, job_row_id) VALUES ('b2','2026-12-28T10:20Z','j2')")
    con.commit(); con.close()
    projects = tmp_path / "projects"; (projects / "-other").mkdir(parents=True)
    rows = R.claude_brief_rows(root=tmp_path, now=dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc),
                               days=4, tele=T, projects=projects)
    assert len(rows) == 1
    r = rows[0]
    assert r["briefs_landed"] == 1 and r["claude_briefs"] == 0 and r["claude_msgs"] == 0
    assert r["turns_per_landed"] == 0 and r["claude_coverage_pct"] == 0.0
