import datetime as dt, os, sqlite3
from swarm.addons import pulse as B

NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)


def test_unreadable_is_never_shown_as_zero_or_as_met(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "_sh", lambda *a: "")
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id, job, ended, tok_in_fresh, tok_output, landed, where_run)")
    m = B.measure_bottlenecks(con, NOW, root=tmp_path)
    assert set(m) == set(B.BOTTLENECKS) and all(v is None for v in m.values())
    assert all(l.startswith("?  ") for l in B.bottleneck_lines(m)[1:])



def test_figures_stand_alone_until_the_config_holds_targets(monkeypatch):
    cfg = {}
    monkeypatch.setattr(B.settings, "get", lambda key, *a: cfg.get(key, {}))
    first = lambda: [l for l in B.bottleneck_lines({"unmerged": 9, "ok_pct": 90}) if "BOTTLENECKS" in l or "unmerged" in l or "ended ok" in l]
    assert first() == ["-- BOTTLENECKS (now) --", "   unmerged lane branches: 9", "   jobs that ended ok, 24 h: 90%"]
    cfg.update({"pulse.targets": {"unmerged": 5, "ok_pct": 85}, "pulse.baselines": {"unmerged": 20}})
    assert first() == ["-- BOTTLENECKS (now | baseline | target) --", "-> unmerged lane branches: 9 | 20 | 5", "ok jobs that ended ok, 24 h: 90% | - | 85%"]


def test_shares_and_restacks(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "_sh", lambda *a: "a: Consumed 1min 30s CPU time.\nb: Consumed 1h 500ms CPU time, 2G memory peak.\n" if a[0] == "journalctl" else "")
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id, job, ended, tok_in_fresh, tok_output, landed, where_run)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", [
        (1, "rv-x", "2026-12-23T10:00Z", 20, 10, 0, "host"), (2, "x", "2026-12-23T10:00Z", 60, 10, 1, "box"),
        (3, "old", "2026-12-20T10:00Z", 999, 0, 1, "host")])
    (tmp_path / "OPS_LOOP.log").write_text("12-20 10:00Z\trestack\trebase: 50 rebased, 1 cached\n12-23 10:00Z\trestack\trebase: 7 rebased, 1 cached\n12-23 11:00Z\trestack\trebase: 3 rebased\n")
    m = B.measure_bottlenecks(con, NOW, root=tmp_path, unmerged=5)
    assert (m["repair_pct"], m["tok_per_land"], m["box_pct"], m["restacks"], m["unmerged"]) == (30, .1, 50, 10, 5)
    assert abs(m["duty_cpu"] - 61.508) < .01


def test_repeats_are_counted_per_brief_and_per_reviewed_tip(tmp_path):
    assert B.worst_runs([("x",), ("x-retry",), ("x-retry-cont",), ("y",)]) == 3
    (tmp_path / "done").mkdir()
    for n, tip in enumerate(("aa..bb", "aa..bb", "aa..cc")):   # the third is a new tip: a review of new work
        p = tmp_path / "done" / f"rvb-r-{n}.md"; p.write_text(f"cwd: /r\n## 1. rv-x ({tip})\n")
        os.utime(p, (NOW.timestamp() - 60,) * 2)
    assert round(B.repeat_reviews(tmp_path, NOW)) == 33


def test_jobs_that_ended_without_a_row_raise_the_alarm(tmp_path):
    con = sqlite3.connect(":memory:"); con.execute("CREATE TABLE jobs (ended)"); con.execute("INSERT INTO jobs VALUES ('2026-12-23T10:00Z')")
    row = lambda t, state: f"{t[11:]}\tfree\tx\t{state}\t{t}\n"
    (tmp_path / "STATUS.tsv").write_text(row("2026-12-23T10:00Z", "ok") + row("2026-12-23T10:30Z", "ok") + row("2026-12-23T10:40Z", "start") + row("2026-12-23T11:50Z", "ok"))
    assert B.unrecorded(con, tmp_path, NOW) == 1   # 10:30 only: 10:00 has its row, 10:40 did not end, 11:50 is too recent


def test_landing_times_and_own_claude_use():
    con = sqlite3.connect(":memory:")
    con.executescript("""CREATE TABLE jobs (id, queued, ended, landed); CREATE TABLE lands (job_row_id, ts); CREATE TABLE claude_usage_proj (day, project, cost_usd);
        INSERT INTO jobs VALUES ('a','2026-12-23T01:00Z','2026-12-23T02:00Z',0),('b','2026-12-23T01:00Z','2026-12-23T02:00Z',0),('c','2026-12-22T01:00Z','2026-12-22T02:00Z',1);
        INSERT INTO lands VALUES ('a','2026-12-23T03:00Z'),('b','2026-12-23T11:00Z');
        INSERT INTO claude_usage_proj VALUES ('2026-12-22','x-swarm-rework',2),('2026-12-22','x-swarm-work-job',50);""")
    within, wait, finished, cents = B.landing_times(con, NOW, "2026-12-22T12:00Z")
    assert within == 50 and abs(wait - 6) < .01 and abs(finished - 5) < .01 and cents == 200
