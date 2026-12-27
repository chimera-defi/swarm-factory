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
