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


def test_payg_lanes_and_order():
    assert R.payg_lanes({"a": {"billing": "payg"}, "b": {"billing": "plan"}, "c": {}}) == ("a",)
    assert R.payg_lanes(None) == ()
    assert R.order("deepseek")[0] == 0 and R.order("prime")[0] == 1 and R.order("zzz")[0] == 2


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


def test_save_value_and_value_lines(tmp_path):
    rows = {"planA": dict(lane="planA", plan_usd=40.0, period="month", win="monthly", used=0.25, jobs=40,
                          spend=0.0, projected_jobs=160.0, jobs_per_usd=4.0, tokens_per_usd=6000.0,
                          cost_per_job=None, band=True, landed=10, cost=10.0, cost_per_ok=0.25, cost_per_landed=None)}
    band = {"median_used": 0.25, "band": ["planA"], "standard": 4.0}
    line = R.save_value(rows, band, tmp_path, NOW)
    assert line.startswith("value: 1 rows -> VALUE.tsv") and (tmp_path / "VALUE.tsv").read_text().splitlines()[0].split("\t") == R.VALUE_COLS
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


def test_reports_open_telemetry_db_read_only(swarm_stack, tmp_path, monkeypatch):
    """Every report reads the live store: a read-write open could lock out or change the runner's writes."""
    from conftest import lane
    swarm_stack({"a": lane()})
    import ops_loop  # noqa: F401  (loads the swarm script, which wires the report add-ons)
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
