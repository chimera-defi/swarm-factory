"""fx-920-rate: between the 10-brief floor and ~two hours of work the fill duties ride the tune pass too,
so a drain that empties such a queue in minutes cannot leave it low until the next 30-min tick."""
from types import SimpleNamespace

import swarm.core.allocator as allocator
import swarm.ops_loop as ops_loop


def _env(tmp_path, queued, target, calls):
    def supply(st):
        calls.append("supply"); return "queued 2: supply-repo-mod-20261230"

    def standing_fill(st):
        calls.append("standing_fill"); return "queued 1: hunt-repo-20261230"

    return SimpleNamespace(
        ROOT=tmp_path, DRY=False, queue_wait_min=lambda: 0,
        jload=lambda p, d: {}, put=lambda *a: None,
        guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: None,
        paid_guard=lambda st: "", heartbeat=lambda st: "", provider_park=lambda st: "",
        lift_holds=lambda st: "", rebalance=lambda st: "",
        refill_tune=ops_loop.refill_tune,
        sw=SimpleNamespace(load=lambda: {"lanes": {}}),
        queued_count=lambda: queued, queue_target=lambda R, env=None: target,
        supply=supply, standing_fill=standing_fill)


def test_below_target_above_the_floor_sources_fill_duties_on_the_tune_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(ops_loop, "refill", lambda st: "full: queue 15/10, running 9/30, load 2")
    calls = []
    allocator.tune(env=_env(tmp_path, queued=15, target=300, calls=calls))
    assert calls == ["supply", "standing_fill"], calls


def test_at_target_fill_duties_stay_off_the_tune_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(ops_loop, "refill", lambda st: "full: queue 400/10, running 9/30, load 2")
    calls = []
    allocator.tune(env=_env(tmp_path, queued=400, target=300, calls=calls))
    assert calls == [], calls
