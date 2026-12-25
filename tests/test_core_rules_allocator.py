"""Wave 3: slot allocator (core.allocator)."""
import pathlib
import sqlite3
import sys
import types

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import allocator as A  # noqa: E402


def test_allocate_preserves_total_and_fills_healthy_headroom():
    lanes = {"a": A.Lane(cap=2), "b": A.Lane(cap=2)}
    caps, moves, unplaced = A.allocate(lanes, 10, eligible_counts={"a": 5, "b": 5})
    assert sum(caps.values()) == 10 and unplaced == 0
    assert caps["a"] <= 8 and caps["b"] <= 8
    assert isinstance(moves, dict)
    six = {n: A.Lane(cap=5) for n in "abcdef"}
    c2, _m2, u2 = A.allocate(six, 30)
    assert sum(c2.values()) == 30 and u2 == 0
    clamped = A.allocate({"big": A.Lane(cap=10, hi=12)}, 8, eligible_counts={"big": 1})[0]
    assert clamped["big"] == 8, "default per-lane max cap is 8"


def test_a_lane_without_a_fresh_quota_reading_never_grows():
    caps = A.allocate({"blind": A.Lane(cap=2, ahead=None), "known": A.Lane(cap=2, ahead=0)}, 8)[0]
    assert caps == {"blind": 2, "known": 6}


def test_allocate_enforces_provider_concurrency_clamp():
    lanes = {"prime": A.Lane(cap=8, hi=8, provider_max_concurrency=4),
             "work": A.Lane(cap=4)}
    caps, moves, unplaced = A.allocate(lanes, 12, eligible_counts={"prime": 5, "work": 5})
    assert caps["prime"] == 4, "prime is clamped to its provider limit"
    assert caps["work"] == 8 and sum(caps.values()) == 12 and unplaced == 0
    assert "prime" in moves and moves["prime"]


def test_allocate_lends_public_only_lane_slots_to_private_work():
    lanes = {"public": A.Lane(cap=4, public_only=True), "private": A.Lane(cap=4)}
    caps, moves, unplaced = A.allocate(lanes, 8, eligible_counts={"public": 0, "private": 6})
    assert caps["public"] < 4 and caps["private"] > 4
    assert caps["public"] >= 1 and caps["private"] <= 8
    assert sum(caps.values()) == 8 and unplaced == 0
    assert "lends to private" in moves["public"]
    running = {"public": A.Lane(cap=4, public_only=True, active=2), "private": A.Lane(cap=4)}
    c2, _m2, _u2 = A.allocate(running, 8, eligible_counts={"public": 0, "private": 6})
    assert c2["public"] == 2, "a running job is never stopped to lend its slot"
    assert sum(c2.values()) == 8


def test_allocate_never_gives_slots_to_payg_parked_held_or_spent_lanes():
    lanes = {"public": A.Lane(cap=4, public_only=True),
             "plan": A.Lane(cap=2),
             "paid": A.Lane(cap=2, payg=True),
             "parked": A.Lane(cap=2, parked=True),
             "held": A.Lane(cap=2, held=True),
             "spent": A.Lane(cap=2, spent=True)}
    caps, moves, _unplaced = A.allocate(lanes, 12, eligible_counts={
        "public": 0, "plan": 10, "paid": 10, "parked": 10, "held": 10, "spent": 10})
    assert caps["paid"] == 2, "payg keeps its share but receives nothing lent"
    assert caps["parked"] == caps["held"] == caps["spent"] == 0
    assert caps["plan"] > 2 and sum(caps.values()) == 12
    assert all("paid" not in why and "lends to paid" not in why for why in moves.values())
    headroom = {"plan": A.Lane(cap=1), "paid": A.Lane(cap=1, payg=True)}
    c2, _m2, _u2 = A.allocate(headroom, 8, eligible_counts={"plan": 5, "paid": 5})
    assert c2["plan"] == 7 and c2["paid"] == 1, "payg never takes free total headroom"


def test_quota_evens_out_and_a_move_is_not_undone():
    lanes = dict(over=A.Lane(8, ahead=30, full=True), under=A.Lane(4, ahead=-30, full=True, usd=20), old=A.Lane(3, ahead=None, full=True))
    caps, _why, left = A.allocate(lanes, 15, moves=2)
    assert {n: c for n, c in caps.items() if c != lanes[n].cap} == {"over": 6, "under": 6} and not left, caps
    lanes["over"] = A.Lane(6, ahead=-30, full=True, moved=-1); lanes["under"] = A.Lane(6, ahead=30, full=True, moved=1)
    caps, _why, left = A.allocate(lanes, 15)
    assert caps == {n: x.cap for n, x in lanes.items()} and not left, caps


def test_replay_of_the_live_fleet_recorded_2026_12_24():
    L = A.Lane
    lanes = dict(free=L(3, hi=4, stay="2 quota holds 1h", landed=0.14), savant=L(0, hi=2, off="set to 0 outside the rebalancer", public_only=True),
                 savantgo=L(0, hi=6, off="set to 0 outside the rebalancer", public_only=True), devin=L(2, lo=2, hi=2, full=True, ahead=None, usd=20),
                 subq=L(2, hi=2, idle=True), hamster=L(2, hi=2, idle=True), haiku=L(1, lo=0, hi=1, idle=True),
                 fireworks=L(8, lo=4, idle=True, ahead=60, usd=80), prime=L(4, hi=4, idle=True, ahead=None, public_only=True),
                 godeepseek=L(3, hi=2, off="quota used up", ahead=63, usd=40))
    caps, why, unplaced = A.allocate(lanes, 29, private_waits=True)
    assert why == {"godeepseek": "quota used up"}, why
    assert caps == {**{n: x.cap for n, x in lanes.items()}, "godeepseek": 0} and unplaced == 7, (caps, unplaced)


def test_a_stale_quota_reading_moves_nothing_and_the_cheaper_plan_fills_first():
    L = A.Lane
    assert A.allocate(dict(stale=L(2, ahead=None, full=True)), 8)[0] == {"stale": 2}
    caps = A.allocate(dict(dear=L(2, usd=80, landed=0.9), cheap=L(2, usd=10, landed=0.1)), 7)[0]
    assert caps == {"dear": 2, "cheap": 5}, caps


def _park_env(tmp_path, cause):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (lane TEXT, ok INT, ended TEXT)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT)")
    con.executemany("INSERT INTO failures VALUES (?,?,?,?,?)",
                    [(str(i), "a", "2026-01-01T00:00:00Z", cause, "provider") for i in range(A.PROVIDER_PARK_N)])
    con.commit()
    con.close()
    saved = []
    env = types.SimpleNamespace(
        sw=types.SimpleNamespace(load=lambda: {"lanes": {"a": {"cap": 3}}}),
        telemetry_file=lambda root: db,
        tele=lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db)),
        save_caps=lambda changes, iso: saved.append(changes),
        ROOT=tmp_path, DRY=False,
    )
    return env, saved


@pytest.mark.parametrize("cause, parked", [("provider_down", True), ("billing_402", False)])
def test_repeated_provider_failures_park_a_lane_but_an_empty_quota_never_does(tmp_path, cause, parked):
    env, saved = _park_env(tmp_path, cause)
    A.provider_park({}, env=env)
    assert bool(saved) is parked and (not parked or saved[0]["a"][:2] == (3, 0))


def test_spiking_flags_a_failing_lane_but_ignores_a_three_lane_shared_outage():
    rows = lambda ln, ok, fail: [("", ln, f"{ln}-ok-{i}", "ok") for i in range(ok)] + [("", ln, f"{ln}-f-{i}", "fail rc=1") for i in range(fail)]
    env = types.SimpleNamespace(sw=types.SimpleNamespace(status_rows=lambda h: rows("a", 1, 4) + rows("b", 0, 3)))
    assert A.spiking(["a", "b"], env=env) == {"a": "4/5 bad in 20 min"}
    shared = types.SimpleNamespace(sw=types.SimpleNamespace(status_rows=lambda h: rows("a", 0, 5) + rows("b", 0, 5) + rows("c", 0, 5)))
    assert A.spiking(["a", "b", "c"], env=shared) == {}
