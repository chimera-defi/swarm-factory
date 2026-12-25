"""Golden test for the schema and migration chain moved to swarm.core.telemetry_schema.

The expected values were recorded once from git main's telemetry.py. They are data here: this test never calls git
and never opens the live telemetry.db.
"""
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

EXPECTED_VERSION = 10
EXPECTED_MASTER_ROWS = 63
# sha256 of json.dumps(rows, separators=(",", ":"), sort_keys=True), where rows are the sorted
# (type, name, tbl_name, sql) sqlite_master rows. This pins every table, index and view byte for byte.
EXPECTED_MASTER_SHA256 = "7f71a801ecc8f869de22a7b079b9912eb092039b036c1c3e0ce8b4ea21ff2331"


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
