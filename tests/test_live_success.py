"""Per-day per-lane/effort success trend with the 5-point, 95%-below-zero flag."""
import datetime as dt
import sqlite3
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from swarm.core import telemetry_views as V


def test_live_success_daily_and_flag():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (ended TEXT, lane TEXT, effort TEXT, ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER)")
    rows = []
    for back in range(1, 8):
        d = (dt.date(2026, 12, 25) - dt.timedelta(days=back)).isoformat() + "T12:00Z"
        for i in range(100):
            rows.append((d, "deepseek", "low", 1, 1 if i < 70 else 0, None, 1 if i < 50 else 0))
            rows.append((d, "deepseek", "high", 1, 1, None, 1 if i < 40 else 0))
    for i in range(10):
        rows.append(("2026-12-25T10:00Z", "deepseek", "low", 1, 0, None, 1 if i < 2 else 0))
        rows.append(("2026-12-25T10:00Z", "deepseek", "high", 1, 1, None, 1 if i < 2 else 0))
    rows.append(("2026-12-25T10:00Z", "deepseek", "low", 0, 0, "restart_stopped", 0))
    rows.append(("2026-12-25T10:00Z", "deepseek", "low", 0, 0, "stopped_requeued", 0))
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", rows)
    out = V.live_success(con, now=dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc))
    today = {(r["lane"], r["effort"]): r for r in out if r["day"] == "2026-12-25"}
    low = today[("deepseek", "low")]
    assert low["n"] == 10 and low["success"] == 0 and low["landed"] == 2 and low["landed_pct"] == 20.0
    assert low["prior_n"] == 700 and low["prior_success_pct"] == 70.0
    assert low["flag"] is True and low["ci95_hi_pt"] < 0
    high = today[("deepseek", "high")]
    assert high["success_pct"] == 100.0 and high["flag"] is False
    assert len({r["day"] for r in out}) == 7


def test_live_success_splits_frame_arms():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id TEXT, ended TEXT, lane TEXT, effort TEXT, ok INTEGER, success INTEGER, fail_cause TEXT, landed INTEGER)")
    con.execute("CREATE TABLE job_settings (id TEXT PRIMARY KEY, frame TEXT)")
    rows, settings = [], []
    for back in range(1, 8):
        d = (dt.date(2026, 12, 25) - dt.timedelta(days=back)).isoformat() + "T12:00Z"
        for arm, ok in (("build-frame", 1), ("build-batch", 0)):
            for i in range(10):
                jid = f"{arm}-{back}-{i}"
                rows.append((jid, d, "deepseek", "low", 1, ok, None, 1))
                settings.append((jid, arm))
    for i in range(10):
        rows.append((f"build-frame-0-{i}", "2026-12-25T10:00Z", "deepseek", "low", 1, 1, None, 1))
        rows.append((f"build-batch-0-{i}", "2026-12-25T10:00Z", "deepseek", "low", 1, 0, None, 1))
        settings.append((f"build-frame-0-{i}", "build-frame"))
        settings.append((f"build-batch-0-{i}", "build-batch"))
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?)", rows)
    con.executemany("INSERT INTO job_settings VALUES (?,?)", settings)
    out = V.live_success(con, now=dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc))
    today = {(r["frame"], r["lane"], r["effort"]): r for r in out if r["day"] == "2026-12-25"}
    assert today[("build-frame", "deepseek", "low")]["success_pct"] == 100.0
    assert today[("build-batch", "deepseek", "low")]["success_pct"] == 0.0
    assert today[("build-batch", "deepseek", "low")]["prior_success_pct"] == 0.0
    assert today[("build-batch", "deepseek", "low")]["flag"] is False
    assert today[("build-frame", "deepseek", "low")]["flag"] is False
