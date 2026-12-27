"""The burn tier file moves the refill and supply numbers; no file or an ended tier leaves the defaults."""
import json
import time

import pytest

from swarm.core import config, refill


@pytest.fixture
def tier(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_ROUTING", str(tmp_path / "routing.json"))
    def put(until=None, **numbers): (tmp_path / "burn-tier").write_text(json.dumps({"tier": "x", "until": until, "numbers": numbers}))
    return put


def test_no_file_or_an_ended_tier_is_the_default(tier):
    assert config.burn("queue_target", 40) == 40
    tier(until=time.time() - 1, queue_target=100)
    assert config.burn("queue_target", 40) == 40
    tier(until=time.time() + 60, queue_target=100)
    assert config.burn("queue_target", 40) == 100 and config.burn("row_cap", 10) == 10


@pytest.mark.parametrize("text", ["", "[1]", "null", '{"until": "2026-12-27", "numbers": {"queue_target": 100}}', '{"numbers": [1, 2]}', '{"tier": "max"}',
                                  '{"until": 0, "numbers": {"queue_target": 100}}', '{"numbers": {"queue_target": "100"}}', '{"numbers": {"queue_target": Infinity}}', '{"numbers": {"queue_target": NaN}}'])
def test_a_broken_file_is_the_default(tier, tmp_path, text):
    (tmp_path / "burn-tier").write_text(text)
    assert config.burn("queue_target", 40) == 40


def test_refill_follows_the_tier(tier):
    need = lambda queued, load=2.0: refill.need(queued, 25, 30, load, 18)[0]
    assert need(39) and not need(41) and not need(39, 47.0)
    tier(queue_target=100)
    assert need(99) and need(99, 47.0) and not need(100)   # max fills a queue the host holds
    tier(queue_target=10)
    assert need(9) and not need(10) and not refill.need(10, 0, 30, 2.0, 18)[0]   # low: idle slots do not refill it either


def test_supply_fills_to_the_tier(tier, monkeypatch):
    from swarm.core import supply
    from types import SimpleNamespace
    monkeypatch.setattr(supply, "queue_target", lambda R, env: 31)
    monkeypatch.setattr(supply, "lanes_with_room", lambda *a, **k: ["l"])
    asked = []
    def env(queued):
        return SimpleNamespace(sw=SimpleNamespace(load=lambda: {"schedule": {"total": 30}, "fill": {"surge_max": 6}, "lanes": {}}), queued_count=lambda: queued,
                               supply_lanes=lambda R, now: asked.append(queued) or [])
    line = lambda q: supply.supply({}, env=env(q))
    assert line(39).startswith("queue 39/40 below floor") and "below floor" not in line(40)
    tier(queue_target=100, supply_max=100)
    assert line(99).startswith("queue 99/100 below floor")
    tier(queue_target=10, supply_max=10)
    assert line(9).startswith("queue 9/10 below floor") and "below floor" not in line(10)
