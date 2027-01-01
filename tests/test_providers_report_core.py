"""Provider report core: the query/rollup/plan-payg calc and formatting moved into
swarm.addons.reports, exercised without any flat root module or live routing config."""
import datetime as dt
import pathlib
import sqlite3
import subprocess
import sys
import types
import urllib.error

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from swarm.addons import reports as R


NOW = dt.datetime(2026, 12, 21, 6, 0, tzinfo=dt.timezone.utc)


class FakeRoute:
    """The slice of routing.py the report functions ask for: window math only."""
    QWIN_S = {"5h": 5 * 3600, "daily": 86400, "weekly": 7 * 86400, "monthly": 30 * 86400}

    def __init__(self, windows=None, now=None):
        self.windows = windows or {}
        self.now = now

    def lane_windows(self, lane, L):
        return [{"kind": k, "resets": "rolling"} for k in self.windows.get(lane, ["monthly"])]

    def meter_line(self, line, now): return None
    def meter_stale(self, m, now, wins): return False
    def _ts(self, ts, now): return self.now if self.now is not None else None
    def load(self): return {"lanes": {}}


class FakeTele:
    """The slice of telemetry.py the report functions ask for."""
    def __init__(self, root, con):
        self.ROOT = pathlib.Path(root)
        self._con = con

    def open_ro(self, path=None): return self._con


def make_db():
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE jobs(lane TEXT, ok INTEGER, landed INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
        " cost_usd REAL, ended TEXT);"
        "CREATE TABLE meter(lane TEXT, window TEXT, ts TEXT, used_frac REAL);"
        "CREATE TABLE lane_hist(lane TEXT, ts TEXT, plan_usd REAL, plan_period TEXT, source TEXT);"
    )
    return con


def add_jobs(con, lane, n, tokens_in=1000, tokens_out=500, cost=0.0, ok=1, landed=0):
    for i in range(n):
        con.execute("INSERT INTO jobs(lane, ok, landed, tokens_in, tokens_out, cost_usd, ended) VALUES(?,?,?,?,?,?,?)",
                    (lane, ok, landed, tokens_in, tokens_out, cost, "2026-12-20T10:00Z"))


def test_verdicts_rules_never_cost_drop_flat_plan():
    rows = [
        dict(lane="keep", jobs=40, ok_pct=95, med_tps=100, cost_per_ok=1.0),
        dict(lane="slow", jobs=40, ok_pct=95, med_tps=30, cost_per_ok=1.0),
        dict(lane="bad", jobs=40, ok_pct=65, med_tps=100, cost_per_ok=1.0),
        dict(lane="few", jobs=10, ok_pct=95, med_tps=30, cost_per_ok=1.0),
        dict(lane="flat", jobs=40, ok_pct=95, med_tps=100, cost_per_ok=100.0, flat_plan=True),
    ]
    R.verdicts(rows)
    got = {r["lane"]: r["verdict"] for r in rows}
    assert got == {"keep": "KEEP", "slow": "DROP", "bad": "DROP", "few": "TOO-FEW-JOBS", "flat": "KEEP"}, got


def test_lane_classes_and_names_come_from_the_lane_config():
    assert R.payg_lanes({"a": {"billing": "payg"}, "b": {"billing": "plan"}, "c": {}}) == ("a",)
    assert R.payg_lanes(None) == ()
    assert [R.flat_lane(L) for L in ({"billing": "plan"}, {"billing": "free"}, {"paid": False}, {"billing": "promo", "paid": False}, {})] == [True, True, True, False, False]
    rows = [{"provider": "Acme Cloud (Pro)"}, {"provider": "Mongo"}, {"provider": "OpenCode Go"}]
    assert R.quota_row(rows, {"provider": "acme cloud"}) is rows[0] and R.quota_row(rows, {"gateway": "go"}) is rows[2] and R.quota_row(rows, {}) is None
    assert R.plan_renewal({"plan_renews": "2026-11-30"}, NOW, 30).strftime("%m-%d") == "12-30" and R.plan_renewal({}, NOW, 30) is None
    out = R.value_lines({n: dict(lane=n, flat=n != "prime", plan_usd=u) for n, u in (("acme", 20), ("zero", None), ("prime", None))}, None)
    assert "within plan" in out[1] and "within plan" not in out[2] and "plan free" in out[3], "a lane's name decides nothing"


def test_quota_report_rows_new_and_old_forms(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "QUOTA_CHROME_2026-12-21.md").write_text(
        "# QUOTA_CHROME 2026-12-21\n"
        "| Provider | Plan | 5h/daily | Weekly | Monthly | Read |\n"
        "|---|---|---|---|---|---|\n"
        "| Open Design | Pro | 40% | 10% | 5% | Dec 21, 2026 05:00Z |\n")
    f, rows = R.quota_report_rows(tmp_path, NOW)
    assert f.name == "QUOTA_CHROME_2026-12-21.md" and len(rows) == 1
    row = rows[0]
    assert row["provider"] == "Open Design"
    assert abs(row["windows"]["5h"]["pct"] - 40.0) < 1e-9
    assert abs(row["windows"]["monthly"]["pct"] - 5.0) < 1e-9
    assert row["read_at"] is not None

    (reports / "QUOTA_CHROME_2026-12-21.md").write_text(
        "# QUOTA_CHROME 2026-12-21\n"
        "| Provider | Plan | Used | Remaining | Resets | Read |\n"
        "|---|---|---|---|---|---|\n"
        "| OMP | Pro | 5h: 10%; weekly: 2% | 90% | Dec 21, 2026 05:00Z | Dec 21, 2026 05:00Z |\n")
    f, rows = R.quota_report_rows(tmp_path, NOW)
    row = rows[0]
    assert abs(row["windows"]["5h"]["pct"] - 10.0) < 1e-9
    assert abs(row["windows"]["weekly"]["pct"] - 2.0) < 1e-9


def test_cell_windows_and_used_pct():
    assert R.cell_windows("5h: 10%; weekly: 2%") == {"5h": 10.0, "weekly": 2.0}
    assert R.used_pct_cell("40% (Mix: 3%)") == 40.0
    assert R.used_pct_cell("no numbers") is None


def test_lane_price_falls_back_to_plan_table():
    con = make_db()
    con.execute("INSERT INTO lane_hist VALUES('fallback', '2026-12-20T00:00Z', 25.0, 'month', 'routing.json')")
    usd, per = R.lane_price("fallback", {"lanes": {}}, con, "routing.json")
    assert (usd, per) == (25.0, "month")
    assert R.lane_price("fallback", {"lanes": {"fallback": {"plan_usd": 9, "plan_period": "week"}}}, con, "routing.json") == (9.0, "week")


def test_value_rows_before_the_first_job_are_empty(tmp_path, monkeypatch):
    """A fresh install has no telemetry.db; opening it read-only printed an error line instead of nothing."""
    from swarm.addons import reports
    from swarm.core import telemetry
    monkeypatch.setattr(telemetry, "ROOT", tmp_path)
    assert reports.value_rows({"lanes": {}}, NOW, tmp_path, tele=telemetry, route=object())[0] == {}


def test_value_rows_plan_and_payg_math(tmp_path):
    con = make_db()
    add_jobs(con, "planA", 40)                 # 40 jobs, 60000 tokens, no cash cost
    con.execute("INSERT INTO meter VALUES('planA', 'monthly', '2026-12-21T05:00Z', 0.25)")
    add_jobs(con, "cash", 10, tokens_in=1000, tokens_out=0, cost=0.5)   # 10 jobs, $5 measured
    con.commit()
    conf = {"lanes": {"planA": {"plan_usd": 40, "plan_period": "month", "gateway": "planA"},
                      "cash": {"billing": "payg", "gateway": "cash"}}}
    tele = FakeTele(tmp_path, con)
    route = FakeRoute({"planA": ["monthly"], "cash": ["daily"]}, now=NOW.timestamp())
    rows, band = R.value_rows(conf, NOW, tmp_path, con, tele, route, "routing.json")
    p = rows["planA"]
    assert p["cost_basis"] == "quota" and abs(p["plan_share"] - 0.25) < 1e-9 and abs(p["cost"] - 10.0) < 1e-9, p
    assert abs(p["projected_jobs"] - 160) < 1e-6 and abs(p["jobs_per_usd"] - 4.0) < 1e-6, p
    assert abs(p["tokens_per_usd"] - 6000) < 1e-6 and abs(p["cost_per_ok"] - 0.25) < 1e-9, p
    c = rows["cash"]
    assert c["payg"] and c["projected_jobs"] is None, c
    assert abs(c["cost_per_job"] - 0.5) < 1e-9 and abs(c["jobs_per_usd"] - 2.0) < 1e-9 and abs(c["tokens_per_usd"] - 2000) < 1e-9, c


def test_value_rows_n_a_under_five_percent(tmp_path):
    con = make_db()
    add_jobs(con, "planA", 4)
    con.execute("INSERT INTO meter VALUES('planA', 'monthly', '2026-12-21T05:00Z', 0.02)")
    con.commit()
    conf = {"lanes": {"planA": {"plan_usd": 8, "plan_period": "month", "gateway": "planA"}}}
    tele = FakeTele(tmp_path, con)
    route = FakeRoute({"planA": ["monthly"]}, now=NOW.timestamp())
    rows, _ = R.value_rows(conf, NOW, tmp_path, con, tele, route, "routing.json")
    p = rows["planA"]
    assert p["used"] == 0.02 and p["projected_jobs"] is None and p["jobs_per_usd"] is None, p


def test_save_value_keeps_older_weeks_across_year_end(tmp_path):
    (tmp_path / "VALUE.tsv").write_text("week\tlane\n2026-W52\tx\n")
    R.save_value({}, None, tmp_path, dt.datetime(2027, 1, 4, tzinfo=dt.timezone.utc))
    assert (tmp_path / "VALUE.tsv").read_text().splitlines()[1:] == ["2026-W52\tx"]


def test_save_value_and_value_lines(tmp_path):
    rows = {"planA": dict(lane="planA", plan_usd=40.0, period="month", win="monthly", used=0.25, jobs=40,
                          spend=0.0, projected_jobs=160.0, jobs_per_usd=4.0, tokens_per_usd=6000.0,
                          cost_per_job=None, band=True, landed=10, cost=10.0, cost_per_ok=0.25, cost_per_landed=None)}
    band = {"median_used": 0.25, "band": ["planA"], "standard": 4.0}
    line = R.save_value(rows, band, tmp_path, NOW)
    assert line.startswith("value: 1 rows -> VALUE.tsv") and (tmp_path / "VALUE.tsv").read_text().splitlines()[0].split("\t") == R.VALUE_COLS
    first = (tmp_path / "VALUE.tsv").read_text().splitlines()[1]
    new_year = dt.datetime(2027, 1, 2, tzinfo=dt.timezone.utc)   # still ISO week 2026-W53
    R.save_value(rows, band, tmp_path, new_year); R.save_value(rows, band, tmp_path, new_year)
    lines = (tmp_path / "VALUE.tsv").read_text().splitlines()
    assert lines[1] == first and len(lines) == 3 and lines[2].startswith("2026-W53\tplanA\t"), lines
    out = R.value_lines(rows, band)
    assert any("planA" in l and "*band" in l for l in out)
    assert any(l.startswith("fair band") for l in out)
    assert "agent37 box price  vm $0.0155/h" in R.value_lines(rows, {**band, "box_usd_per_hour": {"vm": 0.0155}})


def test_study_lines_from_jobs_table(tmp_path):
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, brief_id TEXT, ended TEXT, landed INTEGER,"
                      " tokens_in INTEGER, tokens_out INTEGER, tok_in_fresh INTEGER, tok_output INTEGER);")
    con.execute("INSERT INTO jobs VALUES('1','j1','deepseek','b1','2026-12-20T10:00Z',1,0,0,1000,200)")
    con.commit()
    con.close()
    tele = FakeTele(tmp_path, None)
    tele.db_path = lambda root: pathlib.Path(root) / "telemetry.db"
    tele.open_ro = lambda path=None: sqlite3.connect(path)
    tele.token_parts_sql = lambda a: ("coalesce(j.tok_in_fresh,0)", "0", "coalesce(j.tok_output,0)")
    lines = R.study_lines(tmp_path, days=3, now=NOW, tele=tele)
    assert lines and "swarm study" in lines[0]
    assert any(l.startswith("2026-12-20") and "commits 0" in l for l in lines[1:])
    con = sqlite3.connect(db)   # the study writes one row per lane and model: a day is their sum, not the last row
    con.executescript("CREATE TABLE swarm_day(day TEXT, lane TEXT, commits_landed INTEGER, jobs_landed INTEGER, code_added INTEGER);"
                      "INSERT INTO swarm_day VALUES('2026-12-20','a',4,NULL,90),('2026-12-20','b',3,2,10),('2026-12-20','c',NULL,1,NULL);")
    con.close()
    assert any("commits 7 " in l and "lines+ 100 " in l for l in R.study_lines(tmp_path, days=3, now=NOW, tele=tele)[1:])


def test_north_star_partial_coverage_not_comparable_and_missing_never_zero(tmp_path):
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, brief_id TEXT, brief_type TEXT, started TEXT, ended TEXT,"
                      " ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
                      " tok_in_fresh INTEGER, tok_output INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER);"
                      "CREATE TABLE lands(brief_id TEXT, ts TEXT, job_row_id TEXT);")
    rows = [
        ("1", "j1", "b1", 1, 1000, 100), ("2", "rv-j1", "b2", 1, 400, 100),
        ("3", "rb-j1", "b3", 1, None, None), ("4", "j2", "b4", 1, None, None),
        ("5", "j3", "b5", 1, None, None), ("6", "j4", "b6", 1, None, None),
    ]
    for rid, job, brief, landed, fresh, out in rows:
        con.execute("INSERT INTO jobs(id, job, lane, brief_id, brief_type, started, ended, ok, success, landed, tok_in_fresh, tok_output) "
                    "VALUES(?,?,?,?,?,?,?,1,1,?,?,?)",
                    (rid, job, "fw", brief, "build", "2026-12-20T09:00Z", "2026-12-20T10:00Z", landed, fresh, out))
    con.commit(); con.close()
    tele = types.SimpleNamespace(ROOT=tmp_path, db_path=lambda root: pathlib.Path(root) / "telemetry.db",
                                 open_ro=lambda path=None: sqlite3.connect(path))
    now = dt.datetime(2026, 12, 20, 18, 0, tzinfo=dt.timezone.utc)
    row = R.daily_rows(tmp_path, now=now, days=1, tz="UTC", tele=tele)[0]
    assert row["jobs"] == 6 and row["briefs_landed"] == 6
    assert round(row["tokens_recorded_pct"], 1) == 33.3 and row["comparable"] is False
    assert abs(row["work_tok_per_landed"] - 1100 / 6) < 1e-9 and abs(row["review_tok_per_landed"] - 500 / 6) < 1e-9
    assert row["rebase_tok_per_landed"] is None, "missing tokens are missing, never zero"
    line = R.north_star_lines(tmp_path, days=1, now=now, tz="UTC", tele=tele)[-1]
    assert "n 6" in line and "coverage 33.3%" in line and "not comparable" in line and "tok/landed work" not in line


def test_north_star_prints_accuracy_and_dropped_work_guards_with_coverage(tmp_path):
    import os, time
    repo = tmp_path / "repo"; repo.mkdir()
    def git(*a, at=None):
        env = {**os.environ}
        if at is not None:
            env.update(GIT_AUTHOR_DATE=f"@{at} +0000", GIT_COMMITTER_DATE=f"@{at} +0000")
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True, env=env).stdout.strip()
    git("init", "-q", "-b", "main"); git("config", "user.name", "t"); git("config", "user.email", "t@t")
    t0 = int(time.time()) - 500
    (repo / "a").write_text("base\n"); git("add", "a"); git("commit", "-qm", "base", at=t0)
    (repo / "a").write_text("work1\n"); git("add", "a"); git("commit", "-qm", "work1", at=t0 + 100)
    sha1 = git("rev-parse", "HEAD")
    (repo / "b").write_text("work2\n"); git("add", "b"); git("commit", "-qm", "work2", at=t0 + 150)
    sha2 = git("rev-parse", "HEAD")
    (repo / "a").write_text("fixed\n"); git("add", "a"); git("commit", "-qm", "fix work1", at=t0 + 200)
    db = tmp_path / "telemetry.db"; con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, brief_id TEXT, brief_type TEXT, started TEXT, ended TEXT,"
                      " ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER, tok_in_fresh INTEGER, tok_output INTEGER,"
                      " tok_cache_read INTEGER, tok_cache_write INTEGER);"
                      "CREATE TABLE lands(brief_id TEXT, repo TEXT, merge_sha TEXT, ts TEXT, job_row_id TEXT);")
    for rid, job, brief, ok, landed, fresh in [
        ("1", "j1", "b1", 1, 1, 100), ("2", "j2", "b2", 1, 1, 100),
        ("3", "j3", "b3", 0, 0, 100), ("4", "j4", "b4", 1, 1, 100)]:
        con.execute("INSERT INTO jobs(id, job, lane, brief_id, brief_type, started, ended, ok, success, landed, tok_in_fresh, tok_output) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, job, "fw", brief, "build", "2026-12-20T09:00Z", "2026-12-20T10:00Z", ok, ok, landed, fresh, 0))
    con.execute("INSERT INTO lands VALUES('b1',?,?,?, '1')", (str(repo), sha1, "2026-12-20T11:00Z"))
    con.execute("INSERT INTO lands VALUES('b2',?,?,?, '2')", (str(repo), sha2, "2026-12-20T11:00Z"))
    con.execute("INSERT INTO lands VALUES('b4','','',?, '4')", ("2026-12-20T11:00Z",))
    con.commit(); con.close()
    tele = types.SimpleNamespace(ROOT=tmp_path, db_path=lambda root: pathlib.Path(root) / "telemetry.db",
                                 open_ro=lambda path=None: sqlite3.connect(path))
    now = dt.datetime(2026, 12, 20, 18, 0, tzinfo=dt.timezone.utc)
    row = R.daily_rows(tmp_path, now=now, days=1, tz="UTC", tele=tele)[0]
    assert row["accuracy_pct"] == 50.0 and row["accuracy_cov_pct"] == 66.7
    assert row["dropped_work"] == 1 and row["ended_briefs"] == 4
    line = R.north_star_lines(tmp_path, days=1, now=now, tz="UTC", tele=tele)[-1]
    assert "tok/landed work" in line and "coverage 100.0%" in line
    assert "reworked 50.0% (" in line and "cov 66.7%" in line and "drop 1/4 briefs" in line


def test_north_star_sweep_at_0100z_picks_finished_operator_zone_day(monkeypatch):
    import types
    from swarm.core import scheduler
    from swarm import ops_loop

    monkeypatch.setenv("SWARM_TZ", "America/New_York")
    now = dt.datetime(2026, 12, 25, 1, 0, tzinfo=dt.timezone.utc).timestamp()
    day = ops_loop._Hooks().north_star_day(now)
    seen = []
    env = types.SimpleNamespace(north_star_day=ops_loop._Hooks().north_star_day,
                                north_star_line=lambda n, d: seen.append(d) or f"north {d}")
    assert scheduler.north_star(now, env=env) == "north 2026-12-23"
    assert day == "2026-12-23" and seen == ["2026-12-23"], "01:00Z in New York is 12-24 20:00 local, so 12-23 is the finished day"


def test_pulse_collect_and_render_hermetic(tmp_path, monkeypatch):
    import types
    from swarm.core import telemetry as T
    from swarm.addons import pulse as P

    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "j1.md").write_text("cwd: /tmp\nlane: fw\ndo it\n")
    (tmp_path / "STATUS.tsv").write_text("")
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, brief_type, kind, ended, ok, success, where_run) "
                "VALUES ('1','j1','fw','build','work','2026-12-21T05:30Z',1,1,'host')")
    con.commit(); con.close()
    route = FakeRoute({"fw": ["monthly"]}, now=NOW.timestamp())
    route.lane_quota = lambda *a: None
    route.boost_line = lambda *a: ""
    route.hold_until = lambda *a: 0
    route.quota_window_cell = lambda *a: "-"
    route.quota_readings = lambda *a: {}
    monkeypatch.setitem(P.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(P.PULSE, "telemetry", T)
    monkeypatch.setitem(P.PULSE, "routing", route)
    monkeypatch.setitem(P.PULSE, "ready_tsv", "LAND_READY.tsv")
    monkeypatch.setitem(P.PULSE, "train_json", "merge_train.json")
    monkeypatch.setitem(P.PULSE, "archive_land", types.SimpleNamespace(backlog=lambda *a, **k: {}))
    monkeypatch.setattr(P.release, "behind", lambda *a: 0)
    monkeypatch.setattr(P, "done_unlanded", lambda *a, **k: {"after_h": 6, "n": 0, "unread": 0})
    cfg = {"lanes": {"fw": {"cap": 2, "gateway": "fw", "model": "fw/m"}}, "tick": {"offload_target_pct": 50}}
    d = P.collect(root=tmp_path, cfg=cfg, now=NOW, load=0.5, cores=4)
    text = P.render(d)
    assert "swarm pulse 2026-12-21 06:00Z" in text and "queue 1 (fw 1)" in text
    assert "fw" in text and "offload" in text


def test_pulse_lists_each_active_hold_with_age_and_branches_behind_it(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    from swarm.addons import pulse as P
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "queue").mkdir()
    (tmp_path / "STATUS.tsv").write_text("")
    (tmp_path / "LAND_READY.tsv").write_text(
        "fw\tlane/j1-swarm\t1\tland\tnone\tREADY\textra\n"
        "fw\tlane/j2-swarm\t1\tland\tnone\tREADY\textra\n")
    con = T.connect(); con.commit(); con.close()
    route = FakeRoute({"fw": ["monthly"]}, now=NOW.timestamp())
    route.lane_quota = lambda *a: None; route.boost_line = lambda *a: ""; route.hold_until = lambda *a: 0
    route.quota_window_cell = lambda *a: "-"; route.quota_readings = lambda *a: {}
    monkeypatch.setitem(P.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(P.PULSE, "telemetry", T)
    monkeypatch.setitem(P.PULSE, "routing", route)
    monkeypatch.setitem(P.PULSE, "ready_tsv", "LAND_READY.tsv")
    monkeypatch.setitem(P.PULSE, "train_json", "merge_train.json")
    monkeypatch.setitem(P.PULSE, "archive_land", types.SimpleNamespace(backlog=lambda *a, **k: {}))
    monkeypatch.setattr(P.release, "behind", lambda *a: 0)
    monkeypatch.setattr(P, "done_unlanded", lambda *a, **k: {"after_h": 6, "n": 0, "unread": 0})
    cfg = {"lanes": {"fw": {"cap": 2, "gateway": "fw", "model": "fw/m"}}, "tick": {"offload_target_pct": 50},
           "landing": {"hold": [{"repo": str(tmp_path / "fw"), "owner": "ops", "why": "main red",
                                 "until": NOW.timestamp() + 3600, "since": NOW.timestamp() - 2 * 3600,
                                 "branch": "lane/j1-swarm"}]}}
    d = P.collect(root=tmp_path, cfg=cfg, now=NOW, load=0.5, cores=4)
    line = next(l for l in P.render(d).splitlines() if l.startswith("hold "))
    assert "by ops: main red" in line and "age 2.0h" in line and "branches: lane/j1-swarm" in line, line
    assert "lane/j2-swarm" not in line, "a branch hold lists only the branches behind it"
    assert d["landing"]["holds"][0]["branches"] == ["lane/j1-swarm"]

def test_ab_view_compares_a_lever_on_and_off(tmp_path, monkeypatch, capsys):
    """cmd_ab's report: the on arm's row is diffed against the off arm, not shown alone."""
    import datetime as _dt
    from swarm.core import telemetry as T
    from swarm.addons import views

    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    arms = [("off", 1, 10.0, 0.5, 1000), ("off", 1, 12.0, 0.4, 900),
            ("build-v1", 1, 20.0, 0.3, 800), ("build-v1", 0, 18.0, 0.2, 700)]
    for i, (val, ok, tps, cost, tok) in enumerate(arms):
        rid = f"r{i}"
        con.execute("INSERT INTO jobs (id,job,lane,model,kind,brief_type,ended,ok,success,tps,cost_usd,tokens_in,tokens_out) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (rid, rid, "fw", "fw/m", "build", "build", iso, ok, ok, tps, cost, tok, 0))
        con.execute("INSERT INTO job_settings (id,job,lane,started,model_eff,frame) VALUES (?,?,?,?,?,?)",
                    (rid, rid, "fw", iso, "fw/m", val))
    con.commit(); con.close()
    views.ab_view(T, "fw", "frame")
    out = capsys.readouterr().out
    assert "value\tmodel\tmodels\tjobs" in out and "\noff\t" in out
    assert "build-v1 vs off: ok -50.00 pt, tok/s +8.00, cost/ok +0.05" in out


def test_reports_open_telemetry_db_read_only(swarm_stack, tmp_path, monkeypatch):
    """Every report reads the live store: a read-write open could lock out or change the runner's writes."""
    from conftest import lane
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401  (loads the swarm script, which wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep, scorecard, tokens
    monkeypatch.setattr(T, "ROOT", tmp_path); T.connect().close()
    monkeypatch.setitem(rep.PULSE, "ROOT", tmp_path)
    for m in (pulse, scorecard, tokens):
        monkeypatch.setattr(m, "PULSE", rep.PULSE)
    opened, real = [], sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda db, *a, **kw: (opened.append(str(db)), real(db, *a, **kw))[1])
    now, cfg = dt.datetime.now(dt.timezone.utc), {"lanes": {}}
    rep.value_rows(cfg, now, tmp_path); rep.study_lines(tmp_path, 7, now); rep.daily_rows(tmp_path, now)
    scorecard.stats_build(tmp_path, cfg=cfg, now=now); scorecard.run(False, now, {})
    first = pulse.done_unlanded(tmp_path, now)
    assert pulse.done_unlanded(tmp_path, now, first) is first   # within the hour the tick reuses it, without git
    tokens.main(["--out", str(tmp_path / "t.md"), "--today", f"{now:%F}", "--no-transcripts"])
    db = [p for p in opened if "telemetry.db" in p]
    assert len(db) >= 6 and all("mode=ro" in p for p in db), db


def test_merged_rate_counts_a_task_once_by_its_first_merge(tmp_path):
    from conftest import mkrepo
    from swarm.addons import scorecard
    repo = mkrepo(tmp_path / "repo"); git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()
    sha, at = git("rev-parse", "HEAD"), int(git("log", "-1", "--format=%ct"))
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ends = {"quick": at - 3600, "quick-retry": at - 1800, "late": at - 7 * 3600, "never": at - 3600}
    db = tmp_path / "t.db"; con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (brief_id, ended, success, brief_type)"); con.execute("CREATE TABLE lands (brief_id, repo, merge_sha, basis)")
    con.executemany("INSERT INTO jobs VALUES (?,?,1,'build')", [(b, iso(t)) for b, t in ends.items()])
    con.executemany("INSERT INTO lands VALUES (?,?,?,'proof')", [("quick", str(repo), sha), ("late", str(repo), sha), ("never", str(repo), "0" * 40)])
    con.commit(); con.close()
    T = types.SimpleNamespace(ROOT=tmp_path, open_ro=lambda: sqlite3.connect(db))
    rows = [l.split() for l in scorecard.merged_rate(tele=T, now=dt.datetime.fromtimestamp(at + 40 * 3600, dt.timezone.utc)).splitlines()[1:]]
    assert sum(int(r[1]) for r in rows) == 3, "a retry is the same task"
    assert sum(int(r[1]) * int(r[2].strip("%*")) for r in rows) in (99, 100), "one of three merged within 6 h"


if __name__ == "__main__":
    import tempfile
    import tmpiso; tmpiso.isolate()
    test_verdicts_rules_never_cost_drop_flat_plan()
    test_payg_lanes_and_order()
    with tempfile.TemporaryDirectory() as d: test_quota_report_rows_new_and_old_forms(pathlib.Path(d))
    test_cell_windows_and_used_pct()
    test_lane_price_falls_back_to_plan_table()
    with tempfile.TemporaryDirectory() as d: test_value_rows_plan_and_payg_math(pathlib.Path(d))
    with tempfile.TemporaryDirectory() as d: test_value_rows_n_a_under_five_percent(pathlib.Path(d))
    with tempfile.TemporaryDirectory() as d: test_save_value_and_value_lines(pathlib.Path(d))
    with tempfile.TemporaryDirectory() as d: test_study_lines_from_jobs_table(pathlib.Path(d))
    print("ok providers_report_core")


def test_rework_classes_kept_fixed_later_and_reverted(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    (repo / "base").write_text("b\n")
    subprocess.run(["git", "-C", str(repo), "add", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)

    def land(name):
        (repo / name).write_text(name + "\n")
        subprocess.run(["git", "-C", str(repo), "add", name], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", f"land {name}"], check=True)
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()

    fixed = land("a.txt")
    (repo / "a.txt").write_text("fixed\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fix: a.txt"], check=True)
    reverted = land("b.txt")
    subprocess.run(["git", "-C", str(repo), "revert", "--no-edit", reverted], check=True, capture_output=True)
    kept = land("c.txt")
    got = R.rework_counts(str(repo), [fixed, reverted, kept], days=3)
    assert (got["landed"], got["kept"], got["fixed"], got["reverted"]) == (3, 1, 1, 1), got
    assert got["reworked_pct"] == 66.7, got


def _mkrepo(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    (repo / "base.txt").write_text("b\n")
    subprocess.run(["git", "-C", str(repo), "add", "base.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    return repo


def _land(repo, files):
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "land"], check=True)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def _fix(repo, files, msg):
    for name, text in files.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        subprocess.run(["git", "-C", str(repo), "add", name], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", msg], check=True)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def test_shared_index_rows_only_match_on_overlapping_lines(tmp_path):
    repo = _mkrepo(tmp_path)
    (repo / "REQUIREMENTS.md").write_text("| id | w |\n| 1 | a |\n| 2 | b |\n")
    subprocess.run(["git", "-C", str(repo), "add", "REQUIREMENTS.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "rows"], check=True)
    land_a = _land(repo, {"REQUIREMENTS.md": "| id | w |\n| 1 | A |\n| 2 | b |\n"})
    _fix(repo, {"REQUIREMENTS.md": "| id | w |\n| 1 | A |\n| 2 | b |\n| 3 | c |\n"}, "fix: other row")
    land_b = _land(repo, {"REQUIREMENTS.md": "| id | w |\n| 1 | A |\n| 2 | B |\n| 3 | c |\n"})
    _fix(repo, {"REQUIREMENTS.md": "| id | w |\n| 1 | A |\n| 2 | z |\n| 3 | c |\n"}, "fix: same row")
    got = R.rework_counts(str(repo), [land_a, land_b], days=3)
    # the fix on a different row of the shared index shares no other file and no overlapping line: kept
    # the fix on the row the landing touched overlaps its changed lines: fixed
    assert (got["landed"], got["kept"], got["fixed"], got["reverted"]) == (2, 1, 1, 0), got


def test_shared_index_ignored_when_no_other_file_and_no_overlap(tmp_path):
    repo = _mkrepo(tmp_path)
    (repo / "REQUIREMENTS.md").write_text("| id |\n| 1 | x |\n")
    subprocess.run(["git", "-C", str(repo), "add", "REQUIREMENTS.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "rows"], check=True)
    landed = _land(repo, {"REQUIREMENTS.md": "| id |\n| 1 | x |\n| 2 | y |\n"})
    _fix(repo, {"REQUIREMENTS.md": "| id |\n| 1 | x |\n| 2 | y |\n| 3 | z |\n"}, "fix: append another row")
    got = R.rework_counts(str(repo), [landed], days=3)
    assert (got["kept"], got["fixed"]) == (1, 0), got


def test_direct_revert_counts_without_any_shared_file(tmp_path):
    repo = _mkrepo(tmp_path)
    landed = _land(repo, {"a.txt": "bug\n"})
    _fix(repo, {"other.txt": "x\n"}, f"fix: revert it\n\nThis reverts commit {landed}\n")
    got = R.rework_counts(str(repo), [landed], days=3)
    assert (got["reverted"], got["kept"]) == (1, 0), got


def test_pulse_summary_answer_line_counts_queue_run_cap_and_success():
    """req-verify-8: a repeat question gets the pulse Answer line without a model call."""
    from swarm.addons import operator as op
    d = dict(queue={"fw": 1}, run={"fw": 2}, cap={"fw": 4},
             lane_table={"fw": {"h24": {"jobs": 10, "ok_n": 8}}})
    line = op.pulse_summary(d, env=None)
    assert line == "queue 1; run/cap 2/4; 24h 10 jobs, 80% success", line

def test_rework_line_and_study_report_reworked_share(tmp_path, monkeypatch):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    (repo / "base").write_text("b\n")
    subprocess.run(["git", "-C", str(repo), "add", "base"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    db = tmp_path / "telemetry.db"; con = sqlite3.connect(db)
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, basis TEXT, ts TEXT, proof_ts TEXT)")
    con.execute("INSERT INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts, proof_ts) VALUES('b1',?,'lane/x',?,'','proof',?,?)", (str(repo), sha, ts, ts))
    con.commit(); con.close()
    tele = FakeTele(tmp_path, None)
    tele.db_path = lambda root: pathlib.Path(root) / "telemetry.db"
    want = "rework: landed=1 kept=1 fixed=0 reverted=0 reworked=0.0%"
    assert R.rework_line(days=3, root=tmp_path, now=NOW, tele=tele) == want
    from swarm import cli
    cmd = sys.modules[cli.cmd_study.__module__]   # another file's swarm_stack may have reloaded modules: patch the ones cmd_study reads
    monkeypatch.setitem(cmd.reports.PULSE, "telemetry", tele)
    monkeypatch.setattr(cmd.views, "study_view", lambda *a, **k: None)
    monkeypatch.setattr(cmd.reports, "north_star_lines", lambda **k: [])
    monkeypatch.setattr(cmd, "_telemetry", tele)
    import contextlib, io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cli.cmd_study(types.SimpleNamespace(days=3))
    assert want in buf.getvalue(), buf.getvalue()


def test_index_match_is_by_basename_word_or_extension():
    from swarm.addons import rework as W
    for f in ("REQUIREMENTS.md", "docs/index.html", "a/brief-list.py", "src/x.tsv", "cfg.toml"):
        assert W._idx(f), f
    for f in ("stable.py", "portable.md", "playlist.py", "tables/x.py", "src/required_x.py"):
        assert not W._idx(f), f


def test_line_keys_use_the_plus_and_minus_header_paths(tmp_path):
    from swarm.addons import rework as W
    repo = _mkrepo(tmp_path)
    sha = _land(repo, {"x b/list.md": "-- a/fake\n"})
    subprocess.run(["git", "-C", str(repo), "rm", "-q", "x b/list.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "rm"], check=True)
    gone = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    cache = {}
    W._read_lines(str(repo), [sha, gone], cache)
    assert set(cache[(str(repo), sha)]) == set(cache[(str(repo), gone)]) == {"x b/list.md"}


def test_quota_pulse_shows_a_hand_entered_reading_for_a_lane_with_no_meter(tmp_path):
    from swarm.adapters import probe
    conf = {"lanes": {"local": {"tool": "opencode", "model": "m/x", "cost": "free", "billing": "free"}}}
    probe.operator_meter(tmp_path, conf, "local", "used=55")
    line = next(l for l in probe.quota_pulse_lines(conf, tmp_path) if l.startswith("local"))
    assert "daily 55%" in line and "(operator)" in line, line
    later = probe.quota_pulse_lines(conf, tmp_path, now=__import__("time").time() + 3 * 86400)
    assert "no reading" in next(l for l in later if l.startswith("local"))


def test_daily_scorecard_reads_claude_spend_from_claude_usage_table(tmp_path):
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, brief_id TEXT, brief_type TEXT, started TEXT, ended TEXT,"
                      " ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER);"
                      "CREATE TABLE lands(brief_id TEXT, ts TEXT, job_row_id TEXT);"
                      "CREATE TABLE claude_usage(day TEXT, model TEXT, messages INTEGER, cost_usd REAL);"
                      "INSERT INTO claude_usage VALUES('2026-12-19','claude-sonnet',10,2.5);"
                      "INSERT INTO claude_usage VALUES('2026-12-20','claude-sonnet',20,1621.0);")
    con.execute("INSERT INTO jobs(id, job, lane, brief_id, brief_type, started, ended, ok, success, fail_cause, landed) "
                "VALUES('1','j1','fw','b1','build','2026-12-20T09:00Z','2026-12-20T10:00Z',1,1,NULL,0)")
    con.commit(); con.close()
    tele = types.SimpleNamespace(ROOT=tmp_path, db_path=lambda root: pathlib.Path(root) / "telemetry.db",
                                 open_ro=lambda path=None: sqlite3.connect(path))
    now = dt.datetime(2026, 12, 20, 18, 0, tzinfo=dt.timezone.utc)
    rows = {r["day"]: r for r in R.daily_rows(tmp_path, now=now, days=2, tz="UTC", tele=tele)}
    assert rows["2026-12-19"]["jobs"] == 0 and rows["2026-12-19"]["claude_api_usd"] == 2.5
    assert rows["2026-12-20"]["claude_api_usd"] == 1621.0


def test_daily_rows_parses_each_timestamp_once(tmp_path, monkeypatch):
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, brief_id TEXT, brief_type TEXT, started TEXT, ended TEXT,"
                      " ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
                      " tok_in_fresh INTEGER, tok_output INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER);"
                      "CREATE TABLE lands(brief_id TEXT, ts TEXT, job_row_id TEXT);")
    for i in range(40):
        con.execute("INSERT INTO jobs(id, job, lane, brief_id, brief_type, started, ended, ok, success, landed, tok_in_fresh, tok_output) "
                    "VALUES(?,?,?,?,?,?,?,1,1,1,100,50)",
                    (str(i), f"j{i}", "fw", f"b{i}", "build", "2026-12-20T09:00Z", "2026-12-20T10:00Z"))
    con.commit(); con.close()
    tele = types.SimpleNamespace(ROOT=tmp_path, db_path=lambda root: pathlib.Path(root) / "telemetry.db",
                                 open_ro=lambda path=None: sqlite3.connect(path))
    calls = []
    orig = R.parse_ts

    def counted(value):
        calls.append(value)
        return orig(value)

    monkeypatch.setattr(R, "parse_ts", counted)
    now = dt.datetime(2026, 12, 20, 18, 0, tzinfo=dt.timezone.utc)
    row = R.daily_rows(tmp_path, now=now, days=1, tz="UTC", tele=tele)[0]
    assert row["jobs"] == 40 and row["briefs_landed"] == 40
    assert len(calls) <= 5, calls   # two distinct timestamps, not two parses per job row


def test_scorecard_shows_claude_session_spend_beside_zero_lane_jobs(swarm_stack, tmp_path, monkeypatch):
    """Claude lane jobs record cost 0 while the session telemetry carries the real spend: the scorecard shows both, not a bare $0."""
    from conftest import lane
    swarm_stack({"haiku": lane(tool="claude", model="haiku", gateway="claude", cap=1)})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep, scorecard
    monkeypatch.setattr(T, "ROOT", tmp_path); con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    con.execute("INSERT INTO claude_usage_proj (day, project, model, messages, tokens_in, tokens_out, cache_read, cache_write, cost_usd) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"{now:%F}", "-home-agents-x", "opus", 1, 1, 1, 0, 0, 1769.5))
    con.commit(); con.close()
    monkeypatch.setitem(rep.PULSE, "ROOT", tmp_path)
    for m in (pulse, scorecard):
        monkeypatch.setattr(m, "PULSE", rep.PULSE)
    d = scorecard.stats_build(tmp_path, cfg={"lanes": {"haiku": {"tool": "claude", "gateway": "claude", "model": "haiku", "cap": 1, "privacy": "any"}}}, now=now)
    assert d["fleet"]["claude_sessions_usd_7d"] == 1769.5
    haiku = next(p for p in d["providers"] if p["provider"] == "haiku")
    assert haiku["claude_sessions_usd_7d"] == 1769.5
    assert "Claude sessions telemetry $1,769.50" in scorecard.stats_markdown(d)


def test_merged_rate_leaves_out_jobs_that_have_nothing_to_merge(tmp_path):
    from swarm.addons import scorecard
    db = tmp_path / "t.db"; con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (brief_id, ended, success, brief_type)"); con.execute("CREATE TABLE lands (brief_id, repo, merge_sha, basis)")
    at = int(dt.datetime.now(dt.timezone.utc).timestamp()) - 3600
    iso = dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    jobs = [("build-1", iso), ("landhost-helper-1", iso), ("landprep-helper-1", iso), ("rv-helper-1", iso), ("owner-job-1", iso)]
    con.executemany("INSERT INTO jobs VALUES (?,?,1,'build')", jobs)
    con.commit(); con.close()
    (tmp_path / "done").mkdir(exist_ok=True)
    (tmp_path / "done" / "owner-job-1.md").write_text("cwd: /tmp\nreview: owner\nDo it.\n")
    T = types.SimpleNamespace(ROOT=tmp_path, open_ro=lambda: sqlite3.connect(db))
    rows = [l.split() for l in scorecard.merged_rate(tele=T, now=dt.datetime.fromtimestamp(at + 40 * 3600, dt.timezone.utc)).splitlines()[1:]]
    assert sum(int(r[1]) for r in rows) == 1, "helpers and review: owner are left out of the denominator"
