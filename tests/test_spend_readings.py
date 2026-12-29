"""Scorecard daily spend by provider: cost_day is filled from the same open telemetry read, not a closed one."""
import datetime as dt
import pathlib
import sys
import types

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.addons import scorecard
from swarm.core import telemetry as T


def test_stats_build_fills_cost_day_from_telemetry(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
    ended = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%MZ")
    con = T.connect()
    for rid, ok, cost, landed in (("a", 1, 0.5, 1), ("b", 0, 0.25, 0)):
        con.execute("INSERT INTO jobs (id,job,lane,provider_key,brief_id,attempt_no,success,ok,brief_type,ended,cost_usd,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, rid, "fw", "fireworks", rid, 1, ok, ok, "build", ended, cost, landed))
    con.commit(); con.close()
    routing = types.SimpleNamespace(is_free_lane=lambda *a: False, quota_readings=lambda *a: {},
                                    lane_quota=lambda *a: dict(used_pct=None, windows=[], source="none", age_s=None))
    monkeypatch.setitem(scorecard.PULSE, "telemetry", T)
    monkeypatch.setitem(scorecard.PULSE, "routing", routing)
    d = scorecard.stats_build(tmp_path, cfg={"lanes": {"fw": {"billing": "payg"}}}, now=now)
    day = d["providers"][0]["cost_day"]["2026-12-21"]
    assert day == dict(jobs=2, cost_usd=0.75, cost_per_job=0.375, landed=1, landed_cost_usd=0.5, cost_per_landed=0.5), day


def test_ingest_keeps_unmapped_spend_and_drops_false_quota(tmp_path, monkeypatch):
    """agent37 spend is stored under its provider name; days_observed and resets_at are not quota."""
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime(2026, 12, 27, tzinfo=dt.timezone.utc)
    (tmp_path / "provider_costs.tsv").write_text(
        "2026-12-27T00:00:00+00:00\tfw\tbalance_usd\t9.5\tapi\n"
        "2026-12-27T00:00:00+00:00\tfw\tdays_observed_7d\t7\tapi\n"
        "2026-12-27T00:00:00+00:00\tgo\tgo_rolling_used_pct\t12\tapi\n"
        "2026-12-27T00:00:00+00:00\tgo\tgo_rolling_resets_at\t1735250000\tapi\n"
        "2026-12-27T00:00:00+00:00\tagent37\tbalance_usd\t2.25\tapi\n"
        "2026-12-27T00:00:00+00:00\tagent37\tspend_7d_usd\t3\tapi\n"
        "2026-12-27T00:00:00+00:00\tagent37\tdays_observed_7d\t7\tapi\n"
        "2026-12-27T01:00:00+00:00\tagent37_day\t2026-12-26\t1.5\tapi\n")
    con = T.connect()
    T.ingest_meter_readings(con, tmp_path, {"fw": {"gateway": "fireworks"}, "godeepseek": {"gateway": "go"}}, now)
    rows = set(con.execute("SELECT ts, lane, window, used_frac, spend FROM meter"))
    con.close()
    assert rows == {
        ("2026-12-27T00:00Z", "fw", "balance_usd", None, 9.5),
        ("2026-12-27T00:00Z", "godeepseek", "rolling", 0.12, None),
        ("2026-12-27T00:00Z", "agent37", "balance_usd", None, 2.25),
        ("2026-12-27T00:00Z", "agent37", "spend_7d_usd", None, 3.0),
        ("2026-12-27T01:00Z", "agent37_day", "2026-12-26", None, 1.5),
    }, rows
