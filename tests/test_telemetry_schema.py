"""Golden test for the schema and migration chain moved to swarm.core.telemetry_schema.

The expected values were recorded once from git main's telemetry.py. They are data here: this test never calls git
and never opens the live telemetry.db.
"""
import datetime as dt
import hashlib
import json
import pathlib
import sqlite3
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry as T
from swarm.core import telemetry_schema as S

EXPECTED_VERSION = 40
EXPECTED_MASTER_ROWS = 75
# sha256 of json.dumps(rows, separators=(",", ":"), sort_keys=True), where rows are the sorted
# (type, name, tbl_name, sql) sqlite_master rows. This pins every table, index and view byte for byte.
EXPECTED_MASTER_SHA256 = "2ae657cfae526f84588fc7f32b55016a0d36e3ea3ffc9828677ecb15a88f3ee9"


def master_snapshot(db):
    con = sqlite3.connect(db)
    try:
        rows = con.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name,tbl_name").fetchall()
        version = con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()
    digest = hashlib.sha256(json.dumps(rows, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
    return version, len(rows), digest


def assert_golden(db):
    assert master_snapshot(db) == (EXPECTED_VERSION, EXPECTED_MASTER_ROWS, EXPECTED_MASTER_SHA256)


@pytest.fixture
def isolated_root(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return tmp_path


def seed_v0(db):
    """A user_version-0 database with a few rows in the unmigrated base tables."""
    con = sqlite3.connect(db)
    con.executescript(T.SCHEMA + T.FAIL_SCHEMA)
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,dur_s,wait_s,ok,fail_cause,success,tokens_in,tokens_out,tps,cost_usd,landed,cost_source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("j1|fw|x", "jobx", "fw", "work", "build", "2026-12-20T09:00Z", "2026-12-20T09:01Z", "2026-12-20T09:10Z",
                 540, 60, 1, None, 1, 100, 50, 10.0, 0.01, 0, "estimated"))
    con.execute("INSERT INTO meter VALUES ('2026-12-20T09:00Z','fw','daily',0.2,0.8,0.1)")
    con.execute("INSERT INTO tune VALUES ('2026-12-20T09:00Z','fw',1,2,'test')")
    con.execute("INSERT INTO plan VALUES ('fw',10.0,'month','test','2026-12-01T00:00Z')")
    con.execute("INSERT INTO failures (job,lane,model,ts,cause,detail,brief_id,submitter,repo,brief_bytes,brief_type,kind,has_lane_pin,attempt,parent,blame,brief_head,sub_cause,log_tail) "
                "VALUES ('jobx','fw','m','2026-12-20T09:10Z','timeout','d','jobx','s','r',20,'build','work',0,1,NULL,'provider','h','sub','tail')")
    con.execute("INSERT INTO job_settings (id,job,lane,started,model_eff,boost,variant,speed,cap,running,price_mult,load,where_run,model_pin,frame,surge) "
                "VALUES ('j1|fw|x','jobx','fw','2026-12-20T09:01Z','m',0,'','',1,1,1.0,0.1,'host','','',0)")
    con.commit()
    assert con.execute("PRAGMA user_version").fetchone() == (0,)
    con.close()


def test_new_database_matches_main_golden(isolated_root):
    db = isolated_root / "telemetry.db"
    con = T.connect()
    con.close()
    assert_golden(db)
    assert not list(isolated_root.glob("telemetry.db.v*.bak"))   # nothing pre-existing to back up


def test_seeded_user_version_zero_database_migrates_to_main_golden(isolated_root):
    db = isolated_root / "telemetry.db"
    seed_v0(db)
    con = T.connect()
    con.close()
    assert_golden(db)
    assert (isolated_root / f"telemetry.db.v{len(T.MIGRATIONS)}.bak").exists()


def test_flat_reads_and_patches_reach_schema_owner():
    assert T.SCHEMA is S.SCHEMA and T.FAIL_SCHEMA is S.FAIL_SCHEMA
    assert T.VIEW == S.VIEW and T.V_ATTEMPTS_ALL == S.V_ATTEMPTS_ALL
    assert T.agg() == S.agg() and list(T._views()) == list(S._views())
    assert T.MIGRATIONS is S.MIGRATIONS and T.migrate is S.migrate
    marker = object()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(T, "_m5", marker)
        assert S._m5 is marker and T._m5 is marker
    assert S._m5 is not marker


def test_metric_views_have_per_hour_and_per_lane_model_day_granularity(isolated_root):
    db = isolated_root / "telemetry.db"
    con = T.connect()
    rows = [
        ("b1|fw|1", "b1", "fw", "m1", "2026-12-20T09:05Z", 300, 60, 1, 1, None, 100, 50, 0.01, 1),
        ("b2|fw|1", "b2", "fw", "m2", "2026-12-20T09:40Z", 600, 120, 1, 1, None, 200, 100, 0.02, 0),
        ("b3|fw|1", "b3", "fw", "m1", "2026-12-20T10:15Z", 100, 0, 0, 0, "timeout", None, None, None, 0),
        ("b4|fw|1", "b4", "fw", "m1", "2026-12-21T09:05Z", 50, 10, 1, 1, None, 10, 5, 0.01, 1),
        ("r1|rst|1", "r1", "rst", "m1", "2026-12-20T09:05Z", 300, 60, 1, 1, None, 100, 50, 0.01, 1),
        ("r2|rst|1", "r2", "rst", "m1", "2026-12-20T09:06Z", 300, 60, 0, 0, "restart_stopped", 100, 50, 0.01, 0),
    ]
    con.executemany("INSERT INTO jobs (id,job,lane,model_key,ended,dur_s,wait_s,ok,success,fail_cause,tokens_in,tokens_out,cost_usd,landed,brief_type) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'build')", rows)
    con.commit()
    hour = {tuple(r[:3]): r for r in con.execute("SELECT hour, lane, model, jobs, lands, avg_wait_s, avg_run_s FROM lane_hour")}
    assert hour[("2026-12-20T09", "fw", "m1")][3:] == (1, 1, 60.0, 300.0)
    assert hour[("2026-12-20T09", "fw", "m2")][3:] == (1, 0, 120.0, 600.0)
    assert hour[("2026-12-20T10", "fw", "m1")][3:] == (1, 0, 0.0, 100.0)
    day = {tuple(r[:3]): r for r in con.execute("SELECT day, lane, model, jobs, lands, avg_wait_s, avg_run_s, tokens_in, cost_usd FROM lane_model_day")}
    assert day[("2026-12-20", "fw", "m1")][3:] == (2, 1, 30.0, 200.0, 100, 0.01)
    assert day[("2026-12-20", "fw", "m2")][3:7] == (1, 0, 120.0, 600.0)
    assert day[("2026-12-21", "fw", "m1")][3:] == (1, 1, 10.0, 50.0, 10, 0.01)
    lane_day = con.execute("SELECT jobs, lands, avg_wait_s, avg_run_s FROM lane_day WHERE day='2026-12-20' AND lane='fw'").fetchone()
    assert lane_day == (3, 1, 60.0, 333.0)
    rst = con.execute("SELECT jobs, ok, ok_pct, success_pct FROM lane_day WHERE day='2026-12-20' AND lane='rst'").fetchone()
    assert rst == (2, 1, 100.0, 100.0), rst
    assert con.execute("SELECT sx, run_s FROM v_attempts_all WHERE job='r2'").fetchone() == (None, None)
    con.close()


def test_settings_summary_excludes_restart_interrupted_rows(isolated_root):
    con = T.connect()
    ended = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    rows = [
        ("r1|rst|1", "r1", "rst", "m", ended, 1, 1, None),
        ("r2|rst|1", "r2", "rst", "m", ended, 0, 0, "stopped_requeued"),
    ]
    con.executemany("INSERT INTO jobs (id,job,lane,model,ended,ok,success,fail_cause,brief_type) VALUES (?,?,?,?,?,?,?,?,'build')", rows)
    con.executemany("INSERT INTO job_settings (id,job,lane,started,model_eff) VALUES (?,?,?,?,?)",
                    [(rid, job, lane, ended, model) for rid, job, lane, model, *_ in rows])
    con.commit()
    got = con.execute("SELECT DISTINCT jobs, ok_pct FROM settings_summary WHERE win='24h' AND lane='rst'").fetchall()
    assert got == [(2, 100.0)], got
    con.close()


def test_v21_upgrade_excludes_split_landing_from_build_nochange(isolated_root):
    views = ("lane_day", "lane_model_day", "lane_hour")
    with T.connect() as con:
        for name in views:
            con.execute(f"DROP VIEW {name}")
            con.execute(f"CREATE VIEW {name} AS SELECT 3 AS nochange")
        con.execute("PRAGMA user_version=21")
        con.executemany("INSERT INTO jobs (id,job,lane,brief_type,ok,success) VALUES (?,?,'fw','build',1,0)",
                        [(job, job) for job in ("landprep-x", "landhost-x", "build-x")])
    con.close()
    with T.connect() as con:
        for name in views:
            assert con.execute(f"SELECT nochange FROM {name}").fetchall() == [(1,)]
    con.close()
    assert_golden(isolated_root / "telemetry.db")

def test_box_group_view_amortises_one_setup_over_the_group(isolated_root):
    con = T.connect()
    ended = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    rows = [
        ("1", "g-one", "fw", ended, "box", "agent37", "g-one", 90.0, 100, 50, 1),
        ("2", "g-two", "fw", ended, "box", "agent37", "g-one", 90.0, 200, 100, 0),
        ("3", "solo", "fw", ended, "box", "ssh", "", 30.0, 50, 25, 1),
        ("4", "devin", "fw", ended, "devin", "devin", "", 30.0, 50, 25, 1),
        ("5", "old", "fw", ended, "box", "agent37", None, 30.0, 50, 25, 1),
    ]
    con.executemany("INSERT INTO jobs (id,job,lane,ended,where_run,box_provider,group_id,setup_s,tok_in_fresh,tok_output,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    got = {r[1]: r for r in con.execute("SELECT win, grouping, jobs, covered_jobs, setup_s_per_brief, tokens_per_landed_brief, box_share_pct, coverage_pct FROM v_box_group WHERE win='24h'")}
    assert got["grouped"][1:] == ("grouped", 2, 2, 45.0, 450.0, 40.0, 100.0)
    assert got["ungrouped"][1:] == ("ungrouped", 3, 2, 30.0, 75.0, 60.0, 66.7), got
    con.close()


def test_v27_upgrade_rebuilds_v_landed_cost_day_for_duplicate_lands(isolated_root):
    db = isolated_root / "telemetry.db"
    con = T.connect()
    con.execute("DROP VIEW v_landed_cost_day")
    con.execute(
        "CREATE VIEW v_landed_cost_day AS SELECT day, provider_key, count(*) landed_jobs, round(sum(cost_usd), 6) cost_usd, "
        "round(sum(list_usd), 6) list_usd, sum(tokens) tokens, round(sum(cost_usd) / nullif(count(*), 0), 6) cost_per_landed "
        "FROM v_landed_cost GROUP BY day, provider_key")
    con.execute("PRAGMA user_version=27")
    con.executemany(
        "INSERT INTO jobs (id,job,lane,provider_key,brief_id,ended,cost_usd,tok_in_fresh) VALUES (?,?,'fw','fireworks',?,'2026-12-21T10:00Z',?,10)",
        [("j1", "j1", "b1", 2.0), ("j2", "j2", "b2", 8.0)])
    con.executemany(
        "INSERT INTO lands (brief_id,job_row_id,outcome,ts) VALUES (?,?,?,?)",
        [("b1", "j1", None, "2026-12-21T10:01Z"), ("b2", "j2", "duplicate", "2026-12-21T10:02Z")])
    con.commit()
    assert con.execute("SELECT landed_jobs, cost_usd, cost_per_landed FROM v_landed_cost_day").fetchone() == (2, 10.0, 5.0)
    con.close()
    con = T.connect()
    try:
        assert con.execute("PRAGMA user_version").fetchone() == (len(T.MIGRATIONS),)
        assert con.execute("SELECT landed_jobs, cost_usd, cost_per_landed FROM v_landed_cost_day").fetchone() == (1, 2.0, 2.0)
    finally:
        con.close()


def test_m32_rewrites_malformed_meter_stamps_merging_collisions(isolated_root):
    db = isolated_root / "telemetry.db"
    con = T.connect()
    con.execute("PRAGMA user_version=31")
    con.executemany("INSERT INTO meter VALUES (?,?,?,?,?,?)", [
        ("2026-12-18T05:57:26.080523+00:00Z", "godeepseek", "rolling", 0.25, 0.75, None),
        ("2026-12-18T06:00:00.256436+00:00Z", "godeepseek", "weekly", 1.0, None, None),
        ("2026-12-18T06:00Z", "godeepseek", "weekly", 1.0, 0.0, None),
        ("2026-12-19T07:30:00.999999+00:00Z", "hamster", "balance_usd", None, None, 12.5),
        ("2026-12-19T07:30Z", "hamster", "balance_usd", None, None, None),
        ("2026-12-20T08:00Z", "vercel", "monthly", 0.3, 0.7, None),
        ("2026-12-20T08:00:30.123456+00:00Z", "vercel", "monthly", 0.5, None, 3.0),
    ])
    con.commit(); con.close()
    with T.connect() as con:
        rows = con.execute("SELECT ts, lane, window, used_frac, remaining, spend FROM meter ORDER BY ts, lane, window").fetchall()
        assert rows == [
            ("2026-12-18T05:57Z", "godeepseek", "rolling", 0.25, 0.75, None),
            ("2026-12-18T06:00Z", "godeepseek", "weekly", 1.0, 0.0, None),
            ("2026-12-19T07:30Z", "hamster", "balance_usd", None, None, 12.5),
            ("2026-12-20T08:00Z", "vercel", "monthly", 0.5, 0.7, 3.0),
        ]
        assert con.execute("SELECT count(*) FROM meter WHERE ts NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]Z'").fetchone() == (0,)
    with T.connect() as con:
        assert con.execute("SELECT count(*) FROM meter").fetchone() == (4,)
    assert_golden(db)


def test_box_group_view_counts_every_box_provider_and_reports_coverage(isolated_root):
    con = T.connect()
    ended = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    con.executemany("INSERT INTO jobs (id,job,lane,ended,where_run,box_provider,group_id,setup_s,tok_in_fresh,tok_output,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [("d1", "own-box", "fw", ended, "docker", "docker", "", 12.0, 10, 5, 0),
                     ("h1", "hamster", "fw", ended, "hamster", "hamster", "", 8.0, 10, 5, 0),
                     ("v1", "devin-box", "fw", ended, "devin", "devin", "", 4.0, 10, 5, 0)])
    con.commit()
    row = con.execute("SELECT grouping, jobs, covered_jobs, tokens_per_landed_brief, box_share_pct, coverage_pct FROM v_box_group WHERE win='24h'").fetchone()
    assert row == ("ungrouped", 3, 3, None, 100.0, 100.0), row
    con.close()
