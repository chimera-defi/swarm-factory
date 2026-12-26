"""The weekly 'is the swarm getting better' pulse line."""
import datetime as dt
import sqlite3

from swarm.addons.weekly import weekly_line, weekly_trend

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)


def _db(tmp_path):
    con = sqlite3.connect(tmp_path / "t.db")
    con.executescript("""
CREATE TABLE jobs (id TEXT, job TEXT, lane TEXT, ended TEXT, ok INTEGER);
CREATE TABLE lane_obs (ts TEXT, lane TEXT, running INTEGER, cap INTEGER, queued_for_lane INTEGER);
CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT);
""")
    return con


def test_weekly_line_compares_the_two_weeks(tmp_path):
    con = _db(tmp_path)
    try:
        con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?)", [
            ("a", "j1", "x", "2026-12-13T10:00Z", 1), ("b", "j2", "x", "2026-12-14T10:00Z", 1),
            ("c", "j3", "x", "2026-12-15T10:00Z", 0),
            ("d", "j4", "x", "2026-12-20T10:00Z", 1), ("e", "j5", "x", "2026-12-21T10:00Z", 1),
            ("f", "j6", "x", "2026-12-22T10:00Z", 1), ("g", "j7", "x", "2026-12-23T10:00Z", 0),
        ])
        con.executemany("INSERT INTO lane_obs VALUES (?,?,?,?,?)", [
            ("2026-12-13T00:00Z", "x", 1, 4, 2), ("2026-12-13T06:00Z", "x", 4, 4, 3),
            ("2026-12-20T00:00Z", "x", 0, 4, 5), ("2026-12-20T06:00Z", "x", 2, 4, 1),
        ])
        con.executemany("INSERT INTO failures VALUES (?,?,?,?)", [
            ("j3", "x", "2026-12-15T10:00Z", "timeout"),
            ("j7", "x", "2026-12-23T10:00Z", "timeout"), ("j7", "x", "2026-12-23T11:00Z", "quota"),
        ])
        w = weekly_trend(con, NOW)
        prev, week = w["prev"], w["week"]
        assert prev["jobs"] == 3 and week["jobs"] == 4
        assert abs(prev["okh"] - 2 / 168) < 1e-9 and abs(week["okh"] - 3 / 168) < 1e-9
        assert abs(prev["depth"] - 2.5) < 1e-9 and abs(week["depth"] - 3) < 1e-9
        assert prev["idle"] == 3 * 360 and week["idle"] == 4 * 360 + 2 * 9000
        assert prev["fails"] == {"timeout": 1} and week["fails"] == {"timeout": 1, "quota": 1}
        line = weekly_line(w)
        assert line.startswith("-- weekly better? (7d vs prev 7d) --")
        assert "ok/h 0.01->0.02" in line and "queue depth 2.5->3.0" in line
        assert "idle slot-min 1080.0->19440.0" in line and "timeout 1->1" in line and "quota 0->1" in line
    finally:
        con.close()
