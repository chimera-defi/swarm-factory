"""Token report core: the query, rollup, cost and formatting moved into
swarm.addons.reports, exercised without any flat root module or live telemetry."""
import datetime as dt
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from swarm.addons import tokens as R


def make_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE jobs(id TEXT, job TEXT, lane TEXT, ended TEXT, cost_usd REAL, tokens_in INTEGER,"
        " tokens_out INTEGER, ok INTEGER, landed INTEGER, attempt_no INTEGER, fail_cause TEXT, brief_id TEXT,"
        " success INTEGER, provider TEXT, model TEXT, effort TEXT, provider_key TEXT, route TEXT,"
        " model_key TEXT, model_res TEXT, tok_in_fresh INTEGER, tok_output INTEGER, tok_cache_read INTEGER,"
        " tok_cache_write INTEGER, tok_cache_combined INTEGER, where_run TEXT, plan_name TEXT, plan_usd REAL,"
        " billing TEXT, session_ids TEXT);"
        "CREATE TABLE job_submitters(id TEXT, submitter TEXT, brief_id TEXT);"
        "CREATE TABLE claude_usage(day TEXT, model TEXT, messages INTEGER, tokens_in INTEGER, tokens_out INTEGER,"
        " cache_read INTEGER, cache_write INTEGER, cost_usd REAL);"
        "CREATE TABLE meter(ts TEXT, lane TEXT, window TEXT, used_frac REAL, remaining REAL, spend REAL);"
    )
    jobs = [
        # schema 2 row: model from model_key, fresh/output/cache-write columns
        dict(id="new-a", job="new-a", lane="fireworks", provider_key="fireworks", plan_name="fireworks $8/month",
             billing="plan", model_key="deepseek-v4.1-flash", route="agent37", effort="high",
             tok_in_fresh=30, tok_output=4, tok_cache_read=10, tok_cache_write=5, session_ids="sess-1",
             cost_usd=0.0, ended="2026-12-21T11:00Z", success=1, brief_id="new-a", attempt_no=1),
        # same table but no tok_* values: legacy tokens_in/out and provider/model fall back
        dict(id="old-a", job="old-a", lane="deepseek", provider="opencode", model="opencode/deepseek-v4.1-flash",
             tokens_in=100, tokens_out=20, cost_usd=0.4, ended="2026-12-21T10:00Z", success=1,
             brief_id="old-a", attempt_no=1),
        # prior window
        dict(id="prev-a", job="prev-a", lane="deepseek", provider="opencode", model="opencode/deepseek-v4.1-flash",
             tokens_in=500, tokens_out=50, cost_usd=0.9, ended="2026-12-12T10:00Z", success=1,
             brief_id="prev-a", attempt_no=1),
        # a bare job-name prefix is not an owner
        dict(id="bare-1", job="bare-1", lane="omp", provider_key="omp", model_key="m", cost_usd=0.1,
             ended="2026-12-21T12:00Z", success=0, fail_cause="quota", brief_id="bare-x", attempt_no=2),
    ]
    for r in jobs:
        cols = [k for k in r]
        con.execute("INSERT INTO jobs (" + ",".join(cols) + ") VALUES (" + ",".join("?" * len(cols)) + ")",
                    [r[c] for c in cols])
    con.executemany("INSERT INTO job_submitters VALUES (?,?,?)", [
        ("s1", "writer", "new-a"), ("s2", "desk-b", "old-a"), ("s3", "desk-b", "prev-a"),
        ("s4", "bare", "bare-x")])
    con.execute("INSERT INTO claude_usage VALUES ('2026-12-21','claude-sonnet-5-6',10,100,1000,10000,1000,2.0)")
    con.execute("INSERT INTO meter VALUES ('2026-12-21T12:00Z','fireworks','monthly',0.5,0.5,NULL)")
    con.commit()
    con.close()


class FakeTele:
    """The slice of telemetry.py the token report functions ask for."""
    def __init__(self, path):
        self._path = path
        self.db_path = lambda root: pathlib.Path(root) / "telemetry.db"
        self.claude_stream_totals = None   # transcripts off in these tests

    def open_ro(self, path=None, **kw):
        return sqlite3.connect(path or self._path)


def test_pure_helpers(tmp_path, monkeypatch):
    from swarm.core import config
    p = tmp_path / "routing.json"
    p.write_text('{"site": {"project_prefixes": ["home-u--sessions-", "home-u-workspace-", "home-u-memory-"]}}')
    monkeypatch.setattr(config, "PATH", p)
    cur, prev, c0, c1, p0, p1 = R.token_windows("2026-12-22", 7)
    assert c0 == "2026-12-16" and c1 == "2026-12-22" and p0 == "2026-12-09" and p1 == "2026-12-15"
    assert len(cur) == 7 and len(prev) == 7
    assert R.day_of("2026-12-21T10:00Z") == "2026-12-21" and R.day_of(None) == ""
    assert R.fmt_usd(1.5) == "$1.50" and R.fmt_usd(0) == "$0.00" and R.fmt_usd(0.001) == "$0.0010"
    assert R.fmt_tok(123456) == "123k" and R.fmt_tok(0) == "0"
    assert R.owner_of("-home-u--sessions-desk-b") == "desk-b"
    assert R.owner_of("home-u-workspace-repo-a") == "repo-a"
    assert R.owner_of("home-u-memory-desk-a") == "desk-a"
    assert R.owner_of("tmp-x") == "tmp" and R.owner_of("") == "unknown"


def test_bucket_split_and_spend_table():
    rows = [dict(model="m", tin=1, tout=2, cr=3, cw=4, cost=5.0, n=1)]
    b = R.bucket(rows, ["model"])
    assert b[("m",)]["tin"] == 1 and b[("m",)]["cost"] == 5.0 and R.tok_excl_cache(b[("m",)]) == 7
    c, p = R.split([dict(day="2026-12-21"), dict(day="2026-12-10")], {"2026-12-21"}, {"2026-12-10"})
    assert len(c) == 1 and len(p) == 1
    lines = R.spend_table({("a",): dict(cost=1.0, tin=10, tout=0, cr=0, cw=0)}, {}, ["model"])
    assert lines[0].startswith("| model |")
    assert any(l.startswith("| a |") and "$1.00" in l and "new" in l for l in lines)


def test_load_jobs_schema2_and_legacy(tmp_path):
    db = tmp_path / "telemetry.db"
    make_db(db)
    con = sqlite3.connect(db)
    try:
        out = {j["job"]: j for j in R.token_load_jobs(con, {"2026-12-21"})}
    finally:
        con.close()
    new = out["new-a"]
    assert new["model"] == "deepseek-v4.1-flash" and new["provider"] == "fireworks"
    assert new["tin"] == 30 and new["tout"] == 4 and new["cw"] == 5 and new["schema2"] is True
    assert new["owner"] == "writer"
    old = out["old-a"]
    assert old["model"] == "opencode/deepseek-v4.1-flash" and old["tin"] == 100 and old["tout"] == 20
    assert out["bare-1"]["owner"] == R.TOKEN_NO_OWNER


def test_collect_and_render(tmp_path):
    db = tmp_path / "telemetry.db"
    make_db(db)
    tele = FakeTele(db)
    data = R.token_collect("2026-12-22", 7, db, transcripts=False, projects=None, tele=tele)
    assert data["table_used"] is True and data["cur"] == ("2026-12-16", "2026-12-22")
    assert data["coverage"]["jobs"][2] == 4
    owners = {j["job"]: j["owner"] for j in data["jobs"]}
    assert owners["new-a"] == "writer" and owners["bare-1"] == R.TOKEN_NO_OWNER
    assert data["claude"] and data["claude"][0]["lane"] == "claude-sonnet-5-6"
    text = R.token_render(data, "telemetry.db")
    assert text.startswith("# Token report — 2026-12-22")
    assert "## Changes since 2026-12-16" in text and "## Changes since 2026-12-20" in R.token_render(data, "telemetry.db", "2026-12-20")
    assert "**Result:**" in text and "prior 7 d" in text
    assert "## Spend by provider / plan / model / route / effort" in text
    assert "| fireworks | fireworks $8/month | deepseek-v4.1-flash | agent37 | high |" in text
    assert "Schema 2 columns used" in text and "session ids on 1" in text
    assert "## Waste (7 d)" in text and "## Coverage and method" in text


if __name__ == "__main__":
    import tempfile
    import tmpiso; tmpiso.isolate()
    test_pure_helpers()
    test_bucket_split_and_spend_table()
    with tempfile.TemporaryDirectory() as d:
        test_load_jobs_schema2_and_legacy(pathlib.Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_collect_and_render(pathlib.Path(d))
    print("ok token_report_core")


def test_quota_meter_window_with_no_reading_is_skipped(tmp_path):
    import sqlite3
    m = tmp_path / "meters.json"
    m.write_text('{"lane": {"windows": {"daily": {"used_pct": null}, "weekly": {"used_pct": 95}}}}')
    con = sqlite3.connect(tmp_path / "t.db"); con.execute("CREATE TABLE jobs(id)"); con.commit()
    try:
        lines, pressure = R.token_quota_section(con, meter_files=(m,))
    finally:
        con.close()
    assert any("lane" in l and "weekly 95%" in l for l in lines)
    assert pressure == ["lane weekly 95%"]
