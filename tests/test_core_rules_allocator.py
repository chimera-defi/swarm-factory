"""Wave 3: slot allocator (core.allocator)."""
import json
import os
import pathlib
import re

import time
import sqlite3
import sys
import time
import types

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import allocator as A  # noqa: E402
from swarm.core import config as _config  # noqa: E402
from conftest import lane  # noqa: E402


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


def test_out_of_quota_payg_lane_lends_its_slots_to_lanes_with_room():
    lanes = {"paid": A.Lane(cap=2, payg=True, off="quota used up"), "commandcode": A.Lane(cap=3), "free": A.Lane(cap=1)}
    caps, moves, unplaced = A.allocate(lanes, 6)
    assert caps["paid"] == 0 and caps["commandcode"] + caps["free"] == 6 and unplaced == 0, caps
    assert moves["paid"] == "quota used up"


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


def test_a_parked_lane_is_restored_after_30_min_and_old_failures_do_not_repark(tmp_path):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (lane TEXT, ok INT, ended TEXT)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT)")
    con.executemany("INSERT INTO failures VALUES (?,?,?,?,?)",
                    [(str(i), "a", "2026-01-01T00:00:00Z", "provider_down", "provider") for i in range(A.PROVIDER_PARK_N)])
    con.commit()
    con.close()
    R = {"lanes": {"a": {"cap": 3}}, "bounds": {"a": [0, 5]}}
    saved = []
    def save_caps(changes, iso):
        saved.append(changes)
        for lane, (old, new, why) in changes.items(): R["lanes"][lane]["cap"] = new
    env = types.SimpleNamespace(
        sw=types.SimpleNamespace(load=lambda: R),
        telemetry_file=lambda root: db,
        tele=lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db)),
        save_caps=save_caps, ROOT=tmp_path, DRY=False,
    )
    now, st = time.time(), {}
    assert "3->0" in A.provider_park(st, now=now, env=env)
    assert R["lanes"]["a"]["cap"] == 0 and st["provider_park"]["a"]["until"] == now + A.PROVIDER_PARK_S
    assert A.provider_park(st, now=now + A.PROVIDER_PARK_S - 1, env=env) == "" and R["lanes"]["a"]["cap"] == 0, "still parked before 30 min"
    out = A.provider_park(st, now=now + A.PROVIDER_PARK_S, env=env)
    assert "0->3" in out and R["lanes"]["a"]["cap"] == 3 and "a" not in st.get("provider_park", {}), (out, R, st)
    assert A.provider_park(st, now=now + A.PROVIDER_PARK_S + 1, env=env) == "" and R["lanes"]["a"]["cap"] == 3, "old failures must not re-park after restore"


def test_lane_facts_cuts_a_spiking_lane_and_restores_its_bound_when_it_stops(tmp_path):
    def rows(ok, fail):
        return [("", "a", f"a-ok-{i}", "ok") for i in range(ok)] + [("", "a", f"a-f-{i}", "fail rc=1") for i in range(fail)]
    R = {"lanes": {"a": {"cap": 6, "model": "a/m"}}, "bounds": {"a": [1, 8]},
         "schedule": {"total": 8}, "tick": {"never_park": []}}
    def facts(status):
        env = types.SimpleNamespace(
            swarm_run=types.SimpleNamespace(boost_of=lambda v, now: None, live_ok=lambda n: False,
                                            used_up=lambda v, n: False, LANES={"a": (None, "a", False, 6)}),
            sw=types.SimpleNamespace(status_rows=lambda h: list(status), lane_rate=lambda rs, l: (0, len(rs))),
            sr=types.SimpleNamespace(row_stamp=lambda r: (0, None)),
            tele=lambda: types.SimpleNamespace(classify=lambda *a: ("x", "brief"), degraded=lambda *a: None, limits=lambda l: (0, 2)),
            router=None, routing=types.SimpleNamespace(lane_held=lambda *a: False, quota_windows=lambda *a: [], QWIN_S={}),
            WAITS=re.compile(r"rate limit|quota"), is_paid=lambda n, v: False, jload=lambda p, d: d,
            read=lambda p: "", telemetry_file=lambda root: tmp_path / "missing.db", ROOT=tmp_path,
        )
        return A.lane_facts({}, R, A.conf({}), time.time(), False, False, env=env)
    cut = facts(rows(1, 4))
    assert cut["a"].hi == 4 and "4/5 bad in 20 min" in cut["a"].stay, cut
    back = facts([])
    assert back["a"].hi == 8 and not back["a"].stay, back


def test_spiking_flags_a_failing_lane_but_ignores_a_three_lane_shared_outage():
    rows = lambda ln, ok, fail: [("", ln, f"{ln}-ok-{i}", "ok") for i in range(ok)] + [("", ln, f"{ln}-f-{i}", "fail rc=1") for i in range(fail)]
    env = types.SimpleNamespace(sw=types.SimpleNamespace(status_rows=lambda h: rows("a", 1, 4) + rows("b", 0, 3)))
    assert A.spiking(["a", "b"], env=env) == {"a": "4/5 bad in 20 min"}
    shared = types.SimpleNamespace(sw=types.SimpleNamespace(status_rows=lambda h: rows("a", 0, 5) + rows("b", 0, 5) + rows("c", 0, 5)))
    assert A.spiking(["a", "b", "c"], env=shared) == {}


def _rebal_env(tmp_path, R, *, rates=None, rows1=(), rows2=(), rows6=(), taken=(), briefs=(), paid=()):
    """Minimal ops_loop env for allocator.rebalance/lane_facts."""
    import re
    root = tmp_path / "root"; (root / "live").mkdir(parents=True, exist_ok=True)
    (root / "queue").mkdir(exist_ok=True); (root / "taken").mkdir(exist_ok=True)
    (root / "live" / "idle_lanes.json").write_text("{}")
    (root / "POOL_TUNE.tsv").write_text("ts\tlane\told\tnew\treason\n")
    for i, (txt, age) in enumerate(briefs):
        p = root / "queue" / f"b{i}.md"; p.write_text(txt)
        if age:
            import os
            t = time.time() - age; os.utime(p, (t, t))
    for stem in taken: (root / "taken" / f"{stem}.md").write_text("cwd: /x\n")
    rates = rates or {}
    rows_by = {1: list(rows1), 2: list(rows2), 6: list(rows6)}
    saved = []
    def save(changes, *a):
        saved.append(changes)
        for n, (old, c, _w) in changes.items(): R["lanes"][n]["cap"] = c
    env = types.SimpleNamespace(
        ROOT=root, DRY=False, WAITS=re.compile(r"rate limit|quota|paused \d+ min", re.I),
        sw=types.SimpleNamespace(load=lambda: R, status_rows=lambda h: rows_by.get(h, []),
                                 lane_rate=lambda rows, n: rates.get(n, (10, 10))),
        telemetry_file=lambda r: root / "no.db",
        tele=lambda: types.SimpleNamespace(connect=lambda ro=False: pytest.fail("no telemetry expected")),
        read=lambda p, default="": p.read_text() if p.exists() else default,
        jload=lambda p, default: json.loads(p.read_text()) if p.exists() else default,
        is_paid=lambda n, v: n in paid,
        sr=types.SimpleNamespace(row_stamp=lambda r: (0, 0)),
        routing=types.SimpleNamespace(lane_held=lambda holds, n, v, now: False, quota_windows=lambda v, n: [],
                                      lane_quota=lambda R, n, root, now: None, QWIN_S={}),
        swarm_run=types.SimpleNamespace(boost_of=lambda v, now: None, live_ok=lambda n: True,
                                        used_up=lambda v, n: False, LANES={}, public_brief=lambda cwd, body="", opts=None: True),
        save_caps=save,
    )
    return env, saved


def test_rebalance_keeps_schedule_total_fixed_and_only_moves_provider_shares(tmp_path):
    R = {"schedule": {"total": 10}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 2}, "b": {"cap": 2}, "paid": {"cap": 3, "billing": "payg"}},
         "bounds": {"a": [1, 6], "b": [1, 6], "paid": [0, 3]}}
    env, saved = _rebal_env(tmp_path, R, paid=("paid",))
    A.rebalance({}, now=time.time(), env=env)
    assert saved, "rebalance did not move shares"
    new = saved[-1]
    assert sum(R["lanes"][n]["cap"] for n in R["lanes"]) == 10, "the fixed total includes lanes the tuner does not move"
    assert R["lanes"]["paid"]["cap"] == 3, "a payg lane's share is never moved"
    assert "paid" not in new
    R["schedule"]["total"] = 11
    env2, saved2 = _rebal_env(tmp_path / "2", R, paid=("paid",))
    A.rebalance({}, now=time.time(), env=env2)
    assert sum(R["lanes"][n]["cap"] for n in R["lanes"]) == 11, "the new schedule.total is the fixed total"
    assert "paid" not in saved2[-1]


def test_caps_tune_within_bounds_by_success_rate_limits_and_queue(tmp_path):
    R = {"schedule": {"total": 15}, "rebalance": {"live": True},
         "lanes": {"bad": {"cap": 2}, "good": {"cap": 2}, "limited": {"cap": 2}, "narrow": {"cap": 9}, "low": {"cap": 1}},
         "bounds": {"bad": [1, 6], "good": [1, 6], "limited": [1, 6], "narrow": [1, 5], "low": [2, 4]}}
    env, saved = _rebal_env(tmp_path, R, rows1=[("", "limited", "limited-job1", "rate limit"), ("", "limited", "limited-job2", "quota")],
                            rates={"bad": (1, 10), "good": (10, 10), "limited": (10, 10),
                                   "narrow": (10, 10), "low": (10, 10)})
    A.rebalance({}, now=time.time(), env=env)
    caps = {n: R["lanes"][n]["cap"] for n in R["lanes"]}
    assert caps["bad"] == 2, "a lane with poor success does not grow: %r" % (caps,)
    assert caps["limited"] == 2, "a lane with quota/rate-limit holds does not grow: %r" % (caps,)
    assert caps["narrow"] <= 5, "a cap above its bound is clamped: %r" % (caps,)
    assert caps["low"] >= 2, "a cap below its lower bound is raised: %r" % (caps,)
    assert caps["good"] > 2, "a healthy lane takes the freed slots: %r" % (caps,)
    assert sum(caps.values()) == 15, "the moved caps keep the fixed total"

    R2 = {"schedule": {"total": 4}, "rebalance": {"live": True},
          "lanes": {"busy": {"cap": 2}, "idle": {"cap": 2}},
          "bounds": {"busy": [1, 4], "idle": [1, 4]}}
    env2, saved2 = _rebal_env(tmp_path / "q", R2, rows6=[("", "busy", "j1", "ok"), ("", "busy", "j2", "ok")],
                              taken=("j1", "j2"), briefs=(("cwd: /x\nDo it.\n", 3600),))
    A.rebalance({}, now=time.time(), env=env2)
    assert saved2[-1]["busy"][1] == 3 and saved2[-1]["idle"][1] == 1, saved2


def test_an_idle_lane_never_gives_away_the_slots_of_its_running_jobs(tmp_path):
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"giver": {"cap": 4}, "taker": {"cap": 4}}, "bounds": {"giver": [1, 8], "taker": [1, 8]}}
    jobs = [("giver", f"g{i}") for i in range(3)] + [("taker", f"t{i}") for i in range(4)]
    env, _ = _rebal_env(tmp_path, R, rows6=[("", ln, j, "ok") for ln, j in jobs], taken=[j for _, j in jobs],
                        briefs=(("cwd: /x\nDo it.\n", 3600),))
    A.rebalance({}, now=time.time(), env=env)
    assert {n: v["cap"] for n, v in R["lanes"].items()} == {"giver": 3, "taker": 5}


def test_parked_lane_restores_to_one_when_rebalance_is_live_and_rebalance_grows_it(tmp_path):
    R = {"lanes": {"a": {"cap": 0}, "b": {"cap": 1}}, "bounds": {"a": [0, 5], "b": [1, 5]},
         "schedule": {"total": 4}, "rebalance": {"live": True}}
    env, _saved = _rebal_env(tmp_path, R)
    env.telemetry_file = lambda root: tmp_path / "no.db"
    now = time.time(); st = {"provider_park": {"a": {"cap": 3, "until": now - 1}}}
    out = A.provider_park(st, now=now, env=env)
    assert "0->1" in out and R["lanes"]["a"]["cap"] == 1, (out, R)
    A.rebalance(st, now=now, env=env)
    assert R["lanes"]["a"]["cap"] > 1, R


def test_cap_mult_grows_x1_25_per_clean_finish_and_halves_on_429(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m"}, "b": {"cap": 4, "model": "b/m", "plan_usd": 100}},
         "bounds": {"a": [1, 8], "b": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R, rows1=[("", "a", "q1", "quota")])
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    for i in range(3):
        jid = f"clean-{i}"
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", (jid, jid, "a", iso(now - (3 - i) * 3600), 1, "build", 0))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st = {}
    A.rebalance(st, now=now, env=env)
    assert 6 <= R["lanes"]["a"]["cap"] <= 8, R["lanes"]
    assert R["lanes"]["a"]["cap"] == 7, "x1.25 compounding from base 4 with three clean finishes gives 7"
    before = R["lanes"]["a"]["cap"]
    con = sqlite3.connect(db)
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider"))
    con.commit(); con.close()
    A.rebalance(st, now=now + 1, env=env)
    assert R["lanes"]["a"]["cap"] == before // 2 == 3, ("a 429 halves the raised cap", R["lanes"])
    assert A.cap_from_mult(1, A.cap_mult_down(1.0)) == 0, "the floor can go below one slot for a small base"


def test_learned_provider_limit_keeps_a_grown_lane_under_its_concurrency(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m"}, "b": {"cap": 4, "model": "b/m", "plan_usd": 100}},
         "bounds": {"a": [1, 8], "b": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, detail TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    for i in range(9):
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", (f"clean-{i}", f"clean-{i}", "a", iso(now - (10 - i) * 600), 1, "build", 0))
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider",
                "Too many concurrent requests (limit: 4) | stream error"))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st = {}
    A.rebalance(st, now=now, env=env)
    assert st["cap_mult"]["a"]["provider_max_concurrency"] == 4
    assert R["lanes"]["a"]["cap"] <= 4, ("nine clean finishes grew the lane past the provider's limit of 4", R["lanes"])


def test_cap_mult_land_of_an_already_counted_finish_does_not_step_again(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m"}}, "bounds": {"a": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT)")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", ("j1", "j1", "a", iso(now - 3600), 1, "build", 1))
    con.execute("INSERT INTO lands VALUES (?,?,?,?)", ("brief-j1", "j1", iso(now - 1200), None))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    st = {}
    entries = A.cap_events(st, R, now, A.conf(R), env=env)
    assert entries["a"]["mult"] == A.CAP_STEP, "one finish plus its land row step once, not twice"


def test_a_paid_lane_out_of_quota_lends_its_slots_to_lanes_with_room(tmp_path):
    R = {"schedule": {"total": 6}, "rebalance": {"live": True},
         "lanes": {"paid": {"cap": 2, "billing": "payg"}, "room": {"cap": 2}},
         "bounds": {"paid": [0, 2], "room": [1, 6]}}
    env, _saved = _rebal_env(tmp_path, R, paid=("paid",))
    env.swarm_run.used_up = lambda v, n: n == "paid"
    A.rebalance({}, now=time.time(), env=env)
    assert R["lanes"]["paid"]["cap"] == 0 and R["lanes"]["room"]["cap"] == 6, R["lanes"]


def test_cap_mult_zeroed_small_base_lane_gets_one_job_back_after_cooldown(tmp_path):
    now = float(int(time.time()) // 60 * 60)
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 1, "model": "a/m"}, "b": {"cap": 7, "model": "b/m"}},
         "bounds": {"a": [0, 8], "b": [1, 7]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider"))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st, idle = {}, env.ROOT / "live/idle_lanes.json"
    def tick(t):   # the runner-alive guard reads the file's age against the simulated clock
        os.utime(idle, (t, t)); A.rebalance(st, now=t, env=env)
    tick(now)
    assert R["lanes"]["a"]["cap"] == 0, "one 429 halves a base-1 lane to 0"
    tick(now + 60)
    assert R["lanes"]["a"]["cap"] == 0, "still in cooldown: no job yet"
    tick(now + 3600)
    assert R["lanes"]["a"]["cap"] == 1, ("a zeroed lane must come back for one job after the cooldown", R["lanes"]["a"])


def test_a_paid_lane_gets_its_share_back_when_quota_returns(tmp_path):
    R = {"schedule": {"total": 6}, "rebalance": {"live": True},
         "lanes": {"paid": {"cap": 2, "billing": "payg"}, "room": {"cap": 2}},
         "bounds": {"paid": [0, 2], "room": [1, 6]}}
    env, _saved = _rebal_env(tmp_path, R, paid=("paid",))
    spent = {"up": True}
    env.swarm_run.used_up = lambda v, n: spent["up"] and n == "paid"
    st = {}
    A.rebalance(st, now=time.time(), env=env)
    assert R["lanes"]["paid"]["cap"] == 0 and R["lanes"]["room"]["cap"] == 6, R["lanes"]
    spent["up"] = False
    A.rebalance(st, now=time.time() + 1, env=env)
    assert R["lanes"]["paid"]["cap"] == 2 and R["lanes"]["room"]["cap"] == 4, ("a lent-out paid lane rejoins at its share", R["lanes"])


def test_lane_facts_keeps_a_lanes_provider_concurrency_limit(tmp_path):
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"prime": {"cap": 8, "provider_max_concurrency": 4}, "work": {"cap": 0}},
         "bounds": {"prime": [1, 8], "work": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R)
    facts = A.lane_facts({}, R, A.conf(R), time.time(), True, False, env=env)
    assert facts["prime"].provider_max_concurrency == 4, facts["prime"]
    A.rebalance({}, now=time.time(), env=env)
    assert R["lanes"]["prime"]["cap"] == 4, ("prime stays within the provider concurrency limit", R["lanes"])


def test_a_rebalancer_save_keeps_a_cap_mult_cut_below_the_lower_bound(tmp_path, capsys):
    from conftest import write_routing
    p = tmp_path / "routing.json"
    write_routing(p, {"prime": lane(cap=6)}, schedule={"total": 6}, bounds={"prime": [6, 8]})
    root = tmp_path / "root"; root.mkdir()
    env = types.SimpleNamespace(
        ROOT=root,
        sw=types.SimpleNamespace(save_routing=lambda mut: _config.save_routing(mut, path=str(p))),
        tele=lambda: types.SimpleNamespace(log_tune=lambda *a: None))
    A.save_caps({"prime": (6, 3, "429 backoff below the lower bound")}, env=env)
    saved = json.loads(p.read_text())["lanes"]["prime"]["cap"]
    assert saved == 3, ("a rebalancer cut below the lane's lower bound stays cut", saved)
    err = capsys.readouterr().err
    assert "prime" in err and "3" in err, ("the log shows what was saved", err)


def test_a_rebalancer_save_clamps_the_lanes_it_did_not_cut(tmp_path):
    from conftest import write_routing
    p = tmp_path / "routing.json"
    write_routing(p, {"prime": lane(cap=6), "other": lane(cap=2)}, schedule={"total": 8}, bounds={"prime": [6, 8], "other": [4, 8]})
    root = tmp_path / "root"; root.mkdir()
    env = types.SimpleNamespace(
        ROOT=root,
        sw=types.SimpleNamespace(save_routing=lambda mut: _config.save_routing(mut, path=str(p))),
        tele=lambda: types.SimpleNamespace(log_tune=lambda *a: None))
    A.save_caps({"prime": (6, 3, "429 backoff below the lower bound")}, env=env)
    R = json.loads(p.read_text())["lanes"]
    assert R["prime"]["cap"] == 3 and R["other"]["cap"] == 4, ("only the cut lane keeps its cut", R)


def test_a_hand_edit_save_still_clamps_to_the_lower_bound(tmp_path, capsys):
    from conftest import write_routing
    p = tmp_path / "routing.json"
    write_routing(p, {"prime": lane(cap=6)}, schedule={"total": 6}, bounds={"prime": [6, 8]})
    _config.save_routing(lambda r: r["lanes"]["prime"].__setitem__("cap", 3), path=str(p))
    saved = json.loads(p.read_text())["lanes"]["prime"]["cap"]
    assert saved == 6, ("a hand edit keeps the clamp", saved)
    assert "clamped" in capsys.readouterr().err




def test_a_routing_json_raise_beats_a_learned_provider_limit(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m", "provider_max_concurrency": 8}, "b": {"cap": 0, "model": "b/m", "plan_usd": 100}},
         "bounds": {"a": [1, 8], "b": [0, 0]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, detail TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    for i in range(20):
        con.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?)", (f"clean-{i}", f"clean-{i}", "a", iso(now - (10 - i) * 600), 1, "build", 0))
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider",
                "Too many concurrent requests (limit: 4) | stream error"))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st = {}
    A.rebalance(st, now=now, env=env)
    assert st["cap_mult"]["a"]["provider_max_concurrency"] == 4   # the 429 still learned the provider limit
    assert R["lanes"]["a"]["cap"] > 4, ("routing.json raise 8 starves the lane at the learned 4", R["lanes"])


def test_the_learned_provider_limit_expires_without_a_fresh_failure_row(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m"}, "b": {"cap": 4, "model": "b/m", "plan_usd": 100}},
         "bounds": {"a": [1, 8], "b": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, detail TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider",
                "Too many concurrent requests (limit: 4) | stream error"))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st = {}
    A.rebalance(st, now=now, env=env)
    assert st["cap_mult"]["a"]["provider_max_concurrency"] == 4
    con = sqlite3.connect(db); con.execute("DELETE FROM failures"); con.commit(); con.close()
    A.rebalance(st, now=now + 10, env=env)
    assert "provider_max_concurrency" not in st["cap_mult"]["a"], ("the learned ceiling outlived its window-empty pass", st["cap_mult"]["a"])


def test_a_learned_provider_limit_of_zero_clamps_the_lane_to_zero(tmp_path):
    now = time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    R = {"schedule": {"total": 8}, "rebalance": {"live": True},
         "lanes": {"a": {"cap": 4, "model": "a/m"}, "b": {"cap": 4, "model": "b/m", "plan_usd": 100}},
         "bounds": {"a": [1, 8], "b": [1, 8]}}
    env, _saved = _rebal_env(tmp_path, R)
    db = env.ROOT / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, ended TEXT, ok INTEGER, brief_type TEXT, landed INTEGER DEFAULT 0)")
    con.execute("CREATE TABLE failures (job TEXT, lane TEXT, ts TEXT, cause TEXT, blame TEXT, detail TEXT, PRIMARY KEY (job, lane, ts))")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, job_row_id TEXT, ts TEXT, outcome TEXT)")
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?)", ("429-job", "a", iso(now), "rate_limit_429", "provider",
                "Too many concurrent requests (limit: 0) | stream error"))
    con.commit(); con.close()
    env.telemetry_file = lambda root: db
    env.tele = lambda: types.SimpleNamespace(connect=lambda ro=False: sqlite3.connect(db), limits=lambda lane: (0, None), degraded=lambda *a: None)
    env.sw.save_routing = lambda mut: mut(R)
    st = {}
    A.rebalance(st, now=now, env=env)
    assert st["cap_mult"]["a"]["provider_max_concurrency"] == 0
    assert R["lanes"]["a"]["cap"] == 0, ("learned 0 skipped the clamp", R["lanes"])
