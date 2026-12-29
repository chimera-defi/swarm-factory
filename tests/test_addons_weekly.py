"""The weekly 'is the swarm getting better' pulse line."""
import datetime as dt
import sqlite3

from swarm.addons.weekly import weekly_line, weekly_trend

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)


def _db(tmp_path):
    con = sqlite3.connect(tmp_path / "t.db")
    con.executescript("""
CREATE TABLE jobs (id TEXT, job TEXT, lane TEXT, ended TEXT, ok INTEGER);
CREATE TABLE lane_obs (ts TEXT, lane TEXT, running INTEGER, cap INTEGER, queued_for_lane INTEGER, queue_total INTEGER);
CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT);
""")
    return con


def test_weekly_line_compares_the_two_weeks(tmp_path):
    con = _db(tmp_path)
    try:
        con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?)", [
            ("seed", "j0", "x", "2026-12-12T00:00Z", 1),
            ("a", "j1", "x", "2026-12-13T10:00Z", 1), ("b", "j2", "x", "2026-12-14T10:00Z", 1),
            ("c", "j3", "x", "2026-12-15T10:00Z", 0),
            ("d", "j4", "x", "2026-12-20T10:00Z", 1), ("e", "j5", "x", "2026-12-21T10:00Z", 1),
            ("f", "j6", "x", "2026-12-22T10:00Z", 1), ("g", "j7", "x", "2026-12-23T10:00Z", 0),
        ])
        con.executemany("INSERT INTO lane_obs VALUES (?,?,?,?,?,?)", [
            ("2026-12-13T00:00Z", "x", 1, 4, 2, 2), ("2026-12-13T06:00Z", "x", 4, 4, 3, 3),
            ("2026-12-20T00:00Z", "x", 0, 4, 5, 5), ("2026-12-20T06:00Z", "x", 2, 4, 1, 1),
        ])
        con.executemany("INSERT INTO failures VALUES (?,?,?,?)", [
            ("seed", "x", "2026-12-12T00:00Z", "timeout"),
            ("j3", "x", "2026-12-15T10:00Z", "timeout"),
            ("j7", "x", "2026-12-23T10:00Z", "timeout"), ("j7", "x", "2026-12-23T11:00Z", "quota"),
        ])
        w = weekly_trend(con, NOW)
        prev, week = w["prev"], w["week"]
        assert prev["jobs"] == 3 and week["jobs"] == 4
        assert abs(prev["okh"] - 2 / 168) < 1e-9 and abs(week["okh"] - 3 / 168) < 1e-9
        assert abs(prev["depth"] - 2.5) < 1e-9 and abs(week["depth"] - 3) < 1e-9
        assert prev["idle"] == 3 * 360 and week["idle"] == 4 * 360 + 2 * 360
        assert prev["fails"] == {"timeout": 1} and week["fails"] == {"timeout": 1, "quota": 1}
        line = weekly_line(w)
        assert line.startswith("-- weekly better? (7d vs prev 7d) --")
        assert "ok/h 0.01->0.02" in line and "queue depth 2.5->3.0" in line
        assert "idle slot-min 1080.0->2160.0" in line and "timeout 1->1" in line and "quota 0->1" in line
    finally:
        con.close()


def test_weekly_line_shows_dash_for_windows_without_or_with_partial_data(tmp_path):
    con = _db(tmp_path)
    try:
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?)", ("a", "j1", "x", "2026-12-24T10:00Z", 1))
        w = weekly_trend(con, NOW)
        assert w["prev"]["okh"] is None and w["week"]["okh"] is None
        assert w["prev"]["idle"] is None and w["week"]["idle"] is None
        assert w["prev"]["fails"] is None and w["week"]["fails"] is None
        assert "ok/h - | queue depth - | idle slot-min - | claude tok per landed branch - | failures by cause: -" in weekly_line(w)
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?)", ("b", "j2", "x", "2026-12-19T00:00Z", 1))
        w = weekly_trend(con, NOW)
        assert w["prev"]["okh"] is None and w["week"]["okh"] is not None
    finally:
        con.close()


def test_weekly_depth_uses_the_total_queue_not_only_lane_pins(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "queue").mkdir()
    for i in range(3):
        (tmp_path / "queue" / f"b{i}.md").write_text("cwd: /tmp\nlane: any\nDo it.\n")
    T.observe(NOW, {"x": {"gateway": "x", "model": "x/m", "cap": 1}}, lambda u, k: {})
    con = T.connect()
    try:
        assert con.execute("SELECT max(queue_total) FROM lane_obs").fetchone()[0] == 3
        w = weekly_trend(con, NOW + dt.timedelta(minutes=1))
        assert w["week"]["depth"] == 3
    finally:
        con.close()


def test_a_day_with_missing_sources_says_so(tmp_path):
    from swarm.addons.daily import daily_rows, _day_line
    con = _db(tmp_path)   # no lands, no brief_type: the store cannot say, and no git repo here
    days = daily_rows(con, tmp_path, NOW, days=2)
    assert [d["day"] for d in days] == ["2026-12-25", "2026-12-26"]
    line = _day_line(days[-1])
    assert "MISSING git, lands, jobs" in line and "commits -" in line and "landed own repo -" in line
    assert "-- day 2026-12-26 (part day) --" in line and "(part day)" not in _day_line(days[0])


def test_plain_words_when_code_rises_and_landings_do_not(tmp_path):
    from swarm.addons.daily import _rising_line
    def d(commits, code, own, other=0): return dict(commits=commits, code=code, own=own, other=other)
    prev = [d(1, 10, 2, 1)] * 3; last = [d(3, 50, 1, 3)] * 3; today = [d(0, 0, 0, 5)]
    line = _rising_line(prev + last + today)
    assert "own-repo landed jobs did not (6->3)" in line and "other repos 3->9" in line
    assert _rising_line(prev + [d(3, 50, 4)] * 3 + today) is None
    assert _rising_line(prev + [d(3, 50, 1)] * 3 + today) is not None


def test_part_day_few_landings_does_not_raise_the_line():
    from swarm.addons.daily import _rising_line
    def d(commits, code, own, other=0): return dict(commits=commits, code=code, own=own, other=other)
    prev = [d(1, 10, 2, 20)] * 3; last = [d(3, 50, 4, 0)] * 3; today = [d(0, 0, 0, 0)]
    assert _rising_line(prev + last + today) is None


def test_weekly_line_shows_this_week_when_the_previous_week_has_no_data(tmp_path):
    con = _db(tmp_path)
    try:
        con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?)", [
            ("seed", "j0", "x", "2026-12-18T00:00Z", 1), ("a", "j1", "x", "2026-12-24T10:00Z", 1),
        ])
        con.executemany("INSERT INTO lane_obs VALUES (?,?,?,?,?,?)", [("2026-12-24T00:00Z", "x", 1, 4, 2, 2), ("2026-12-24T06:00Z", "x", 4, 4, 2, 2)])
        con.executemany("INSERT INTO failures VALUES (?,?,?,?)", [
            ("seed", "x", "2026-12-18T00:00Z", "seed"), ("j", "x", "2026-12-24T10:00Z", "timeout"),
        ])
        w = weekly_trend(con, NOW)
        assert w["prev"]["okh"] is None and w["week"]["okh"] is not None
        assert w["prev"]["depth"] is None and w["week"]["depth"] == 2
        assert w["prev"]["fails"] is None and w["week"]["fails"] == {"timeout": 1}
        line = weekly_line(w)
        assert "ok/h ?->0.01" in line and "queue depth ?->2.0" in line
        assert "idle slot-min ?->1080.0" in line and "timeout ?->1" in line
    finally:
        con.close()


def test_lane_obs_starting_mid_previous_window_prints_question_for_depth_and_idle(tmp_path):
    con = _db(tmp_path)
    try:
        con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?)", [
            ("seed", "j0", "x", "2026-12-10T00:00Z", 1), ("a", "j1", "x", "2026-12-24T10:00Z", 1),
        ])
        obs = []
        t = dt.datetime(2026, 12, 15, 0, 0, tzinfo=dt.timezone.utc)
        while t <= dt.datetime(2026, 12, 26, 6, 0, tzinfo=dt.timezone.utc):
            obs.append((t.strftime("%Y-%m-%dT%H:%MZ"), "x", 1, 4, 2, 2)); t += dt.timedelta(hours=12)
        con.executemany("INSERT INTO lane_obs VALUES (?,?,?,?,?,?)", obs)
        w = weekly_trend(con, NOW)
        assert w["prev"]["depth"] is None and w["prev"]["idle"] is None
        assert w["week"]["depth"] == 2 and w["week"]["idle"] is not None
        line = weekly_line(w)
        assert "queue depth ?->2.0" in line and "idle slot-min ?->" in line
    finally:
        con.close()
