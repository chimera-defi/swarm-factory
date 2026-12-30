"""ASKS 989 never-empty: a tune pass whose refill rows ran out below the queue_low_wake floor sources further
real work on the same pass (supply, then standing_fill) instead of leaving the queue low until the next long tick."""
from types import SimpleNamespace

import swarm.core.allocator as allocator
import swarm.ops_loop as ops_loop

RAN_OUT = "queue 4/10, running 9/30, load 2; rows 0: -; leftovers 0: -; unlanded -; skipped 6 operator, 5 over cap, 6 parked"


def test_rows_ran_out_below_the_floor_sources_further_real_work_on_the_tune_pass(tmp_path, monkeypatch):
    calls, logged = [], []
    monkeypatch.setattr(ops_loop, "refill", lambda st: RAN_OUT)

    def supply(st):
        calls.append("supply"); return "queue 4/10 below floor; queued 2: supply-repo-mod-20261230"

    def standing_fill(st):
        calls.append("standing_fill"); return "queued 1: hunt-repo-20261230"

    env = SimpleNamespace(
        ROOT=tmp_path, DRY=False, queue_wait_min=lambda: 0,
        jload=lambda p, d: {}, put=lambda *a: None,
        guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: logged.append((name, line)),
        paid_guard=lambda st: "", heartbeat=lambda st: "", provider_park=lambda st: "",
        lift_holds=lambda st: "", rebalance=lambda st: "",
        refill_tune=ops_loop.refill_tune,
        queued_count=lambda: 4, supply=supply, standing_fill=standing_fill)
    allocator.tune(env=env)
    assert calls == ["supply", "standing_fill"], calls
    assert [n for n, _ in logged if n == "supply"] and [n for n, _ in logged if n == "standing_fill"], logged


def test_fill_duties_stay_off_the_tune_pass_above_the_floor(tmp_path, monkeypatch):
    calls, logged = [], []
    monkeypatch.setattr(ops_loop, "refill", lambda st: "full: queue 12/10, running 9/30, load 2")

    def supply(st):
        calls.append("supply"); return ""

    def standing_fill(st):
        calls.append("standing_fill"); return ""

    env = SimpleNamespace(
        ROOT=tmp_path, DRY=False, queue_wait_min=lambda: 0,
        jload=lambda p, d: {}, put=lambda *a: None,
        guard_duty=lambda st, duty: duty(st),
        log_line=lambda name, line: logged.append((name, line)),
        paid_guard=lambda st: "", heartbeat=lambda st: "", provider_park=lambda st: "",
        lift_holds=lambda st: "", rebalance=lambda st: "",
        refill_tune=ops_loop.refill_tune,
        queued_count=lambda: 12, supply=supply, standing_fill=standing_fill)
    allocator.tune(env=env)
    assert calls == [], calls
