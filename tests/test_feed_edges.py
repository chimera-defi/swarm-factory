import json
import time

from swarm.addons import feed


def _lane(pool="poolA", cap=1, gateway=None, fallback=False):
    L = {"pool": pool, "cap": cap}
    if gateway:
        L["gateway"] = gateway
    if fallback:
        L["fallback"] = True
    return L


def test_holds_missing_file_returns_empty(tmp_path):
    assert feed.holds(tmp_path, now=time.time() + 10) == {}


def test_holds_bad_json_returns_empty(tmp_path):
    (tmp_path / "pauses.json").write_text("{not json")
    assert feed.holds(tmp_path, now=time.time() + 10) == {}


def test_holds_expired_hold_is_dropped(tmp_path):
    (tmp_path / "pauses.json").write_text(json.dumps({"holds": {"laneA": time.time() - 10}}))
    assert feed.holds(tmp_path, now=time.time()) == {}


def test_pool_ready_skips_fallback_lane(tmp_path):
    lanes = {"fallback-lane": _lane(fallback=True), "ok": _lane()}
    out = feed.pool_ready(lanes, tmp_path, now=time.time() + 10)
    assert "fallback-lane" not in out.get("poolA", {})


def test_pool_ready_skips_zero_cap_lane(tmp_path):
    lanes = {"zerocap": _lane(cap=0), "ok": _lane()}
    out = feed.pool_ready(lanes, tmp_path, now=time.time() + 10)
    assert "zerocap" not in out.get("poolA", {})


def test_pool_ready_skips_held_lane(tmp_path):
    (tmp_path / "pauses.json").write_text(json.dumps({"holds": {"held-lane": time.time() + 100}}))
    lanes = {"held-lane": _lane(), "ok": _lane()}
    out = feed.pool_ready(lanes, tmp_path, now=time.time())
    assert "held-lane" not in out.get("poolA", {})


def test_pool_ready_skips_held_gateway_lane(tmp_path):
    (tmp_path / "pauses.json").write_text(json.dumps({"holds": {"gw": time.time() + 100}}))
    lanes = {"via-gw": _lane(gateway="gw"), "ok": _lane()}
    out = feed.pool_ready(lanes, tmp_path, now=time.time())
    assert "via-gw" not in out.get("poolA", {})


def test_lane_counts_empty_without_telemetry_db(tmp_path):
    assert feed.lane_counts(tmp_path, now=time.time()) == {}
