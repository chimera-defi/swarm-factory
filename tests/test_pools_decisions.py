"""Pool/quota start decisions match the old run.py rules: expected values were captured from the
pre-move run.py (HEAD) over this table of lane states, then asserted against swarm.core.pools.
Hermetic: temp ROOT, a fixed routing dict, no network. Run: python3 -m pytest tests/test_pools_decisions.py -q"""
import calendar
import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time

import pytest

from conftest import REPO, lane, mkrepo, write_routing
from swarm.core import worker

NOW = 1_000_000.0
EXPECTED = {   'boost_of:go': None,
    'eff_cap:api': 1,
    'eff_cap:free': 2,
    'eff_cap:fw': 2,
    'eff_cap:go': 2,
    'eff_cap:held': 1,
    'eff_cap:plain': 1,
    'go_plan_lane:api': False,
    'go_plan_lane:free': False,
    'go_plan_lane:fw': False,
    'go_plan_lane:go': True,
    'go_plan_lane:held': False,
    'go_plan_lane:plain': False,
    'is_429': True,
    'is_429b': False,
    'job_cost_cap:api': 0.5,
    'job_cost_cap:free': None,
    'job_cost_cap:fw': None,
    'job_cost_cap:go': None,
    'job_cost_cap:held': None,
    'job_cost_cap:plain': None,
    'lane_hold_until:api': 0,
    'lane_hold_until:free': 0,
    'lane_hold_until:fw': 0,
    'lane_hold_until:go': 0,
    'lane_hold_until:held': 1099999.0,
    'lane_hold_until:plain': 0,
    'long_hold_backed:api': True,
    'long_hold_backed:free': True,
    'long_hold_backed:fw': True,
    'long_hold_backed:go': False,
    'long_hold_backed:held': True,
    'long_hold_backed:plain': True,
    'over_quota_target:api': False,
    'over_quota_target:free': False,
    'over_quota_target:fw': False,
    'over_quota_target:go': False,
    'over_quota_target:held': False,
    'over_quota_target:plain': False,
    'parse_cost': 3.5,
    'plan_usd:api': 0.0,
    'plan_usd:free': 0.0,
    'plan_usd:fw': 5.0,
    'plan_usd:go': 20.0,
    'plan_usd:held': 3.0,
    'plan_usd:plain': 0.0,
    'pool_config_native_false': False,
    'pool_model:fw': ['fireworks/m', None],
    'pool_models:fw': ['fireworks/m'],
    'pool_peers:api': [],
    'pool_peers:free': ['go'],
    'pool_peers:fw': ['go'],
    'pool_peers:go': [],
    'pool_peers:held': ['go'],
    'pool_peers:plain': [],
    'pool_yield:api': 'share',
    'pool_yield:free': False,
    'pool_yield:fw': True,
    'pool_yield:go': 'share',
    'pool_yield:held': 'share',
    'pool_yield:plain': False,
    'quota_ratio:api': 0.0,
    'quota_ratio:free': 0.0,
    'quota_ratio:fw': 0.0,
    'quota_ratio:go': 0.0,
    'quota_ratio:held': 0.0,
    'quota_ratio:plain': 0.0,
    'slot_cap:api': 1,
    'slot_cap:free': 2,
    'slot_cap:fw': 2,
    'slot_cap:go': 2,
    'slot_cap:held': 1,
    'slot_cap:plain': 1,
    'starts_used:api': 0.0,
    'starts_used:free': 0.0,
    'starts_used:fw': 0.0,
    'starts_used:go': 0.0,
    'starts_used:held': 0.0,
    'starts_used:plain': 0.0,
    'task_priority:7': 7,
    'used_up:api': False,
    'used_up:free': False,
    'used_up:fw': False,
    'used_up:go': False,
    'used_up:held': False,
    'used_up:plain': False,
    'wants_slot:api': True,
    'wants_slot:free': True,
    'wants_slot:fw': True,
    'wants_slot:go': True,
    'wants_slot:held': False,
    'wants_slot:plain': True,
    'window_used:api': 0.0,
    'window_used:free': 0.0,
    'window_used:fw': 0.0,
    'window_used:go': 0.0,
    'window_used:held': 0.0,
    'window_used:plain': 0.0}


def _state():
    return {
        "go":   lane(model="go/gpt", gateway="go", cap=2, pool="p", plan_usd=20, budget_jobs=4, reset="rolling:18000"),
        "fw":   lane(model="fireworks/m", gateway="fireworks", cap=2, pool="p", plan_usd=5, budget_jobs=4, reset="rolling:18000"),
        "free": lane(model="free/m", gateway="free", cap=2, pool="p", cost="free", reset="rolling:18000"),
        "plain": lane(model="plain/m", gateway="plain", cap=1),
        "api":  lane(model="api/m", gateway="api", cap=1, billing="payg", job_usd=0.5),
        "held": lane(model="held/m", gateway="heldgw", cap=1, pool="p", plan_usd=3, budget_jobs=2, reset="rolling:18000"),
    }


def test_pool_decisions_match_old_run(swarm_stack):
    lanes = _state()
    st = swarm_stack(lanes)
    run = st.load("run")
    run.pools.active = {"go": 0, "fw": 2, "free": 0, "plain": 0, "api": 0, "held": 0}
    run.pools.paused = {"heldgw": NOW + 99999}
    run.pools.backoff = {"api": NOW + 99999}
    run.pools.gated = {}
    run.pools.look_after = {}
    run.pools.lane_stops = {}
    run.pools.METER = {}
    run.pools.METER_RESET = {}
    run.pools.STOPPING = [False]
    run.pools.hold_causes = {}
    from swarm.core.quota import reset_window
    cur = reset_window("rolling:18000", NOW)[0]
    run.pools.starts = {"go": [cur, 2], "fw": [cur, 3]}

    res = {}
    def rec(k, fn):
        try:
            res[k] = fn()
        except Exception as e:
            res[k] = f"ERR:{type(e).__name__}:{e}"
    for lane in lanes:
        rec(f"pool_yield:{lane}", lambda l=lane: run.pool_yield(l))
        rec(f"eff_cap:{lane}", lambda l=lane: run.eff_cap(l))
        rec(f"wants_slot:{lane}", lambda l=lane: run.wants_slot(l, NOW))
        rec(f"slot_cap:{lane}", lambda l=lane: run.slot_cap(l))
        rec(f"pool_peers:{lane}", lambda l=lane: sorted(run.pool_peers(l, NOW)))
        rec(f"starts_used:{lane}", lambda l=lane: round(run.starts_used(l), 6))
        rec(f"window_used:{lane}", lambda l=lane: None if run.window_used(l) is None else round(run.window_used(l), 6))
        rec(f"used_up:{lane}", lambda l=lane: run.used_up(run.R["lanes"].get(l, {}), l))
        rec(f"go_plan_lane:{lane}", lambda l=lane: run.go_plan_lane(l))
        rec(f"plan_usd:{lane}", lambda l=lane: run.plan_usd(l))
        rec(f"over_quota_target:{lane}", lambda l=lane: run.over_quota_target(l, NOW))
        rec(f"quota_ratio:{lane}", lambda l=lane: round(run.quota_ratio(l, NOW), 6))
        rec(f"lane_hold_until:{lane}", lambda l=lane: run.lane_hold_until(l))
        rec(f"long_hold_backed:{lane}", lambda l=lane: run.long_hold_backed(l, NOW + 100000, NOW))
        rec(f"job_cost_cap:{lane}", lambda l=lane: run.job_cost_cap(l))
    rec("task_priority:7", lambda: run.task_priority({"opts": {"priority": 7}}))
    rec("is_429", lambda: run.is_429("HTTP 429 too many requests"))
    rec("is_429b", lambda: run.is_429("all good"))
    rec("parse_cost", lambda: run.parse_cost('{"cost": 1.5} {"cost": 2.0}'))
    rec("pool_models:fw", lambda: run.pool_models(run.R["lanes"]["fw"]))
    rec("boost_of:go", lambda: run.boost_of(run.R["lanes"]["go"], NOW))
    rec("pool_model:fw", lambda: run.pool_model(run.R["lanes"]["fw"], {"speed": "fast"}))
    rec("pool_config_native_false", lambda: "enabled_providers" in run.pool_config(run.R["lanes"]["fw"]))

    res = json.loads(json.dumps(res))   # tuples read back as lists, matching how the old values were captured
    assert res == EXPECTED


def test_importing_run_inside_the_runner_keeps_the_live_state(tmp_path):
    """`swarm run` wires the runner; rebase and done_push then import run. That must be the same module, not a
    second copy that configures pools again and forgets the running jobs."""
    code = """
from swarm.app import runner
m = runner()
m.active["fw"] = 3
import run
assert run is m and m.active["fw"] == 3 and m.pools._run is m
"""
    routing = write_routing(tmp_path / "routing.json", _state())
    repo = REPO
    env = {**os.environ, "SWARM_TEST": "1", "SWARM_ROUTING": str(routing), "SWARM_ROOT": str(tmp_path), "PYTHONPATH": str(REPO / "src")}
    r = subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]


def test_timed_lane_boost(swarm_stack):
    st = swarm_stack({"a": lane(model="a/std"), "b": lane(model="b/fast")})
    r = st.load("run")
    L = {"model": "a/std", "models": [], "boost": {"model": "a/fast", "until": time.time() + 60, "cap": 6}}
    assert r.pool_model(L, {})[0] == "a/fast"
    assert r.pool_model(L, {"model": "a/std"})[0] == "a/std"
    assert "a/fast" in r.pool_models(L)
    T = {**L, "tiers": {"priority": 9, "normal": [{"model": "a/spot"}]}}
    assert r.tier_plan(T, {}) == [] and r.tier_plan({**T, "boost": None}, {})[0]["model"] == "a/spot", "a timed boost beats the price tiers"
    assert "fast" in r.pool_config({**L, "base_url": "u"})["provider"]["a"]["models"], "boost model registered under provider a"
    # an unprefixed boost id takes the lane's provider prefix (pool_model, pool_models, pool_config)
    L2 = {"model": "a/std", "boost": {"model": "fast", "until": time.time() + 60}}
    assert r.pool_model(L2, {})[0] == "a/fast"
    assert "a/fast" in r.pool_models(L2)
    assert set(r.pool_config({**L2, "base_url": "u"})["provider"]["a"]["models"]) == {"std", "fast"}
    assert r.pool_models({"model": "a/std", "boost": {"model": "accounts/fireworks/routers/ultra", "until": 0}})[-1] == "a/accounts/fireworks/routers/ultra"
    L["boost"]["until"] = time.time() - 1
    assert r.pool_model(L, {})[0] == "a/std" and r.boost_of(L) is None
    assert r.boost_of({"boost": {"model": "m", "until": "2999-01-01T00:00:00Z"}})
    assert r.boost_of({"boost": {"model": "m", "until": "bad"}}) is None
    # ISO UTC parsed host-timezone independently (calendar.timegm), not mktime - time.timezone
    H = {"model": "a/std", "boost": {"model": "a/fast", "until": "2026-06-21T12:00:00Z"}}
    assert r.boost_of(H, now=calendar.timegm((2026, 6, 21, 11, 59, 59))) and not r.boost_of(H, now=calendar.timegm((2026, 6, 21, 12, 0, 1)))


def test_model_less_tier_entry_runs_the_lane_pin_and_retries_429(swarm_stack):
    st = swarm_stack({"a": lane(model="fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex")})
    r = st.load("run")
    L = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex",
         "tiers": {"priority": 1000, "normal": [{"fallback_on_429": True}, {}]}}
    plan = r.tier_plan(L, {})
    assert [p["model"] for p in plan] == [L["model"], L["model"]]
    assert plan[0]["fallback_on_429"] is True and plan[1]["fallback_on_429"] is False
    assert r.pool_models(L) == [L["model"]]


def test_cmd_zdr_header_guard_and_422_retry(swarm_stack, tmp_path):
    sec = tmp_path / "secrets"; sec.mkdir()
    cc_key, fw_key = "sk-commandcode-SENTINEL==", "sk-fireworks-SENTINEL="
    for name, val in (("cc.key", cc_key), ("fw.key", fw_key)):
        p = sec / name; p.write_text(val); p.chmod(0o600)
    lanes = {
        "commandcode": {**lane(model="commandcode/deepseek-v4.1-flash", gateway="cc", cap=2, privacy="public"),
                        "pool": "dsflash", "reset": "daily", "budget_jobs": 40,
                        "base_url": "https://api.commandcode.ai/provider/v1", "key": str(sec / "cc.key")},
        "fireworks": {**lane(model="fireworks/auto", gateway="fw", cap=1),
                      "pool": "dsflash", "reset": "daily",
                      "base_url": "https://api.fireworks.ai/inference/v1", "key": str(sec / "fw.key")},
    }
    st = swarm_stack(lanes)
    routing, r = st.load("swarm.core.config"), st.load("run")
    L, F = r.R["lanes"]["commandcode"], r.R["lanes"]["fireworks"]
    assert r.zdr_lane(L) and not r.zdr_lane(F)

    # 1. header on every request + CMD_ZDR in the launcher env; the same env goes to the host and to the box
    env = r.pool_env(L)
    assert env["CMD_ZDR"] == "1", env
    opts = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["commandcode"]["options"]
    assert opts["headers"] == {"x-cmd-zdr": "1"}, opts
    assert cc_key not in env["OPENCODE_CONFIG_CONTENT"], "key written into the provider config"
    ea = r.pool_env_attempt(L, None)
    assert ea["CMD_ZDR"] == "1" and json.loads(ea["OPENCODE_CONFIG_CONTENT"])["provider"]["commandcode"]["options"]["headers"] == {"x-cmd-zdr": "1"}
    fe = r.pool_env(F)
    assert "CMD_ZDR" not in fe and "headers" not in json.loads(fe["OPENCODE_CONFIG_CONTENT"])["provider"]["fireworks"]["options"]

    # 2. fail closed: a ZDR lane whose provider path cannot carry the flag refuses to start
    keyless = {k: v for k, v in L.items() if k != "key"}
    for why, bad in (("via_gateway", {**L, "via_gateway": True}), ("native", {**L, "native": True}), ("keyless", keyless)):
        with pytest.raises(RuntimeError, match="x-cmd-zdr"):
            r.zdr_guard(bad)
    assert r.zdr_guard(F) is None

    # 3. a 422 cmd_zdr_no_providers is read and routes the brief to the next lane, never a retry without the flag
    (st.root / "out" / "j1.commandcode.log").write_text('providerID=commandcode modelID=x error=AI_APICallError: HTTP 422 cmd_zdr_no_providers\n')
    assert r.zdr_refused("j1.commandcode.log") is True and r.zdr_refused("missing.log") is False
    assert r.zdr_lane(L) and r.zdr_refused("j1.commandcode.log")
    assert routing.retry_lane(r.R, "commandcode", {"commandcode"}) == "fireworks"
    (st.root / "out" / "j2.commandcode.log").write_text('row = "cmd_zdr_no_providers" if zdr else "model not found"\nZDR_NO_PROVIDERS = re.compile(r"cmd_zdr_no_providers|\\b422\\b[^\\n]{0,100}\\bzdr\\b", re.I)\n')
    assert r.zdr_refused("j2.commandcode.log") is False, "quoting the ZDR error text in the job log is not a provider refusal"


def test_anthropic_credit_error_is_a_provider_quota():
    msg = "Your credit balance is too low to access the Anthropic API."
    assert worker.QUOTA.search(msg)


def test_parse_cost_json_and_text_lines(swarm_stack):
    st = swarm_stack({})
    r = st.load("run")
    assert r.parse_cost("") is None and r.parse_cost(None) is None
    assert r.parse_cost('{"cost": 0.001}') == 0.001
    assert r.parse_cost('{"cost": 0.5}\n{"cost": 0.25}') == 0.75
    assert r.parse_cost("total cost: $3\n") == 3.0
    assert r.parse_cost("cost usd = 1e2") == 100.0
    assert r.parse_cost("no numbers here") is None
    assert r.parse_cost('{"cost": 1e999}') is None   # non-finite fails closed


def test_over_target_yield_at_take_time(swarm_stack, monkeypatch, tmp_path):
    lanes = {
        "fireworks": {**lane(model="fw/m", gateway="fw", cap=6), "pool": "dsflash", "reset": "daily", "budget_jobs": 5000},
        "commandcode": {**lane(model="cc/m", gateway="cc", cap=4), "pool": "dsflash", "reset": "daily", "budget_jobs": 5000},
        "opendesign": {**lane(model="od/m", gateway="od", cap=3), "pool": "dsflash", "reset": "daily", "budget_jobs": 100},
    }
    st = swarm_stack(lanes)
    r = st.load("run")
    r.SPACING = 0
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    T = st.root
    repo = mkrepo(tmp_path / "repo")

    now = time.time()
    con = sqlite3.connect(T / "telemetry.db")
    try:
        con.execute("CREATE TABLE jobs (lane TEXT, ended TEXT)")
        ended = dt.datetime.fromtimestamp(now - 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for ln, n in (("fireworks", 20), ("commandcode", 5), ("opendesign", 4)):
            con.executemany("INSERT INTO jobs VALUES (?,?)", [(ln, ended)] * n)
        con.commit()
    finally:
        con.close()
    iso = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    (T / "METERS.md").write_text(f"fireworks 5h=33% at={iso}\ncommandcode 5h=10% at={iso}\nopendesign 5h=50% at={iso}\n")

    def take(ln):
        r.running.clear(); r.pools.active[ln] = 0
        t = r.take(ln)
        if t:
            t["file"].unlink()
        return t

    assert r.quota_ratio("fireworks") > 1.0 and r.over_quota_target("fireworks")
    assert not r.pool_yield_targets("fireworks", now).isdisjoint({"commandcode"})
    (T / "queue" / "over-target.md").write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
    os.utime(T / "queue" / "over-target.md", (now - 300, now - 300))
    assert take("fireworks") is None, "an over-target lane must not use its job shortfall to take another brief"
    t = take("commandcode"); assert t and t["id"] == "over-target", t


def test_take_never_starts_a_lane_whose_meter_says_it_is_out_of_quota(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"fw": lane(model="fw/m", gateway="fw", cap=2, quota_windows=[{"kind": "5h"}])})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))
    (st.root / "METERS.md").write_text(f"fw 5h=100% at={stamp(time.time())}\n")
    f = st.root / "queue" / "q.md"
    f.write_text(f"cwd: {repo}\nlane: fw\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 300, time.time() - 300))
    assert r.pools.used_up(r.R["lanes"]["fw"], "fw") is True
    assert r.take("fw") is None and f.exists()


def test_an_empty_balance_stop_survives_midnight_a_day_limit_does_not(swarm_stack):
    st = swarm_stack({"primepaid": lane(billing="payg", floor_usd=1), "deepseek": lane(billing="payg")})
    r = st.load("run")
    stop = {"day": "2020-01-01", "lanes": ["primepaid", "deepseek"], "floor": {"primepaid": 1.0}}
    (st.root / "PAID_STOP.json").write_text(json.dumps(stop))
    assert r.paid_halted("primepaid") and not r.paid_halted("deepseek")


def test_a_concurrency_error_is_a_short_doubling_backoff_not_a_quota_window(swarm_stack, monkeypatch):
    st = swarm_stack({"g": lane(gateway="g", reset="daily")})
    r = st.load("run")
    monkeypatch.setattr(r.pools, "conc_backoff", {})
    monkeypatch.setattr(r.pools, "paused", {})
    lane_conf = {"gateway": "g", "reset": "daily"}
    waits = [r.pools.pool_hold(lane_conf, "concurrency limit exceeded") - time.time() for _ in range(4)]
    assert [round(w / 60) for w in waits] == [1, 2, 4, 5]


def test_a_prime_concurrency_refusal_is_a_short_backoff_on_host_and_box(swarm_stack, monkeypatch):
    st = swarm_stack({"prime": {**lane(gateway="prime", model="prime/m"), "pool": "prime", "reset": "daily"}})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "conc_backoff", "held_at"):
        monkeypatch.setattr(r.pools, d, {})
    line = ('timestamp=2026-12-24T00:00:00Z level=ERROR run=prime-job service=opencode session=ses_0123456789abcdefghij '
            'message="stream error" providerID=prime modelID=prime/m '
            'error.error="AI_APICallError: Too many concurrent requests for this model (limit: 4). Try again shortly."')
    assert line.lower().find("too many concurrent") > 160
    for box in (False, True):
        r.pools.paused.clear(); r.pools.conc_backoff.clear(); r.pools.backoff.clear(); r.pools.hold_causes.clear()
        landmark = time.time()
        r._execute.quota_hold("prime", {"id": "p"}, line, box=box)
        now = time.time()
        assert r.pools.hold_causes.get("prime") == "concurrency"
        assert landmark <= r.pools.paused["prime"] <= now + 300
        assert r.pools.backoff.get("prime") is None


def test_an_error_quoted_from_another_model_is_not_this_lanes_quota(swarm_stack):
    st = swarm_stack({"go": lane(tool="opencode")})
    r = st.load("run")
    line = ('timestamp=x level=ERROR run=own message="stream error" providerID={} modelID=deepseek-v4.1 '
            'error.error="AI_APICallError: Free usage limit reached."')
    mine, foreign = line.format("opencode-go"), line.format("other")
    assert r.provider_error_lines(mine + "\n" + foreign, "go", "opencode-go/deepseek-v4.1") == [mine]


def test_a_zen_free_limit_holds_only_the_lane_until_reset(swarm_stack):
    """Host and box quota handlers honor the daily allowance once the lane is exhausted."""
    st = swarm_stack({"free": lane(tool="opencode", model="opencode/deepseek-v4.1-flash-free", gateway="zen-free", billing="free", boxes_only=True)})
    r = st.load("run")
    line = ('timestamp=2026-12-28T05:44:59.203Z level=ERROR run=84d55d3d message="stream error" providerID=opencode '
            'modelID=deepseek-v4.1-flash-free error.error="AI_APICallError: Free usage limit reached. This workspace has OpenCode Go"')
    assert not r.CREDITS.search(line) and r.QUOTA.search(line)
    for box in (False, True):
        for d in ("paused", "backoff", "hold_causes", "held_at"):
            getattr(r.pools, d).clear()
        r._execute.quota_hold("free", {"id": "z"}, line, box=box)
        now = time.time()
        assert r.pools.hold_causes.get("free") == "free-limit", r.pools.hold_causes
        assert not r.pools.balance_held("free", now), r.pools.hold_causes
        assert not r.pools.paused.get("zen-free")
        assert r.pools.paused["free"] == r.pools.free_reset(line, now)


def test_a_spent_devin_quota_blocks_until_the_reading_goes_stale(swarm_stack, monkeypatch):
    st = swarm_stack({"devin": lane(tool="devin", model="claude-x", gateway="devin", quota_windows=[{"kind": "daily"}])})
    r = st.load("run")
    monkeypatch.setattr(r, "live_ok", lambda lane: False)
    monkeypatch.setattr(r._offload, "live_ok", lambda lane: False)
    stamp = lambda t: time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))
    (st.root / "METERS.md").write_text(f"devin daily=100 (out_of_quota 403) at={stamp(time.time())}\n")
    assert not r.devin_ok("devin")
    (st.root / "METERS.md").write_text(f"devin daily=100 (out_of_quota 403) at={stamp(time.time() - 3 * 86400)}\n")
    assert r.devin_ok("devin"), "an old line must never block the lane for good"


def test_an_api_job_is_stopped_once_its_running_cost_passes_its_cap(swarm_stack, tmp_path):
    st = swarm_stack({"apihaiku": lane(job_usd=2), "devin": lane()})
    r = st.load("run")
    log = tmp_path / "job.log"
    log.write_text('{"cost": 1.5}\n')
    assert r.job_over_cap("apihaiku", log) is None
    log.write_text('{"cost": 1.5}\n{"cost": 2.5}\n')
    assert r.job_over_cap("apihaiku", log) == (4.0, 2.0) and r.job_over_cap("devin", log) is None


def test_paid_stop_blocks_only_its_lane_and_a_stale_file_blocks_nobody(swarm_stack):
    stack = swarm_stack({"paid": lane(billing="payg", daily_usd=5), "plan": lane(billing="plan"), "apix": lane(job_usd=0.5), "apiy": lane()})
    run = stack.load("run")
    today = time.strftime("%Y-%m-%d", time.gmtime())

    def halted(name="paid", **rec):
        (stack.root / "PAID_STOP.json").write_text(json.dumps({"day": today, "lanes": ["paid", "plan"], **rec}))
        return run.paid_halted(name)

    assert halted(limit=5, spend={"paid": 6}) is True
    assert halted("apix", limit=5) is False and halted("plan") is False, "plan lanes are never dollar-stopped"
    assert halted(day="2020-01-01") is False, "yesterday's day limit"
    assert halted(limit=4, spend={"paid": 6}) is False, "the ceiling in the config changed"
    assert halted(limit=5, spend={"paid": 5}) is False, "spend is not over the ceiling"
    assert (run.job_cost_cap("apix"), run.job_cost_cap("apiy"), run.job_cost_cap("paid")) == (0.5, None, None), "no limit unless the lane sets one"


def test_three_provider_errors_in_a_row_clear_the_boost_and_other_failures_do_not(swarm_stack):
    boosted = "accounts/fireworks/routers/ultra"
    stack = swarm_stack({"fw": lane(boost={"model": boosted, "until": time.time() + 3600, "cap": 1})})
    run = stack.load("run")
    used = run.boost_of(run.R["lanes"]["fw"])["model"]

    def strikes(text, state, n):
        (stack.root / "out" / "j.log").write_text(text)
        for _ in range(n): run.boost_failure("fw", used, state, "j.log")
        return "boost" in json.loads(stack.routing.read_text())["lanes"]["fw"]

    assert strikes("tool use error in step 2", "fail rc=1", 5)
    assert strikes("Unexpected server error", "fail check_failed", 5)
    assert strikes("HTTP 503 from provider", "outage", 2)
    assert strikes("all good", "ok", 1)
    assert strikes("HTTP 503 from provider", "outage", 2), "an ok run resets the count"
    assert not strikes("HTTP 503 from provider", "outage", 1), "the dearer boosted model must stop being used"


def test_starved_yield_keeps_brief_when_peer_cannot_start(swarm_stack, monkeypatch, tmp_path):
    lanes = {
        "fw": {**lane(model="fw/m", gateway="fw", cap=6), "pool": "dsflash", "reset": "daily", "budget_jobs": 5000},
        "cc": {**lane(model="cc/m", gateway="cc", cap=4), "pool": "dsflash", "reset": "daily", "budget_jobs": 40},
    }
    st = swarm_stack(lanes)
    r = st.load("run")
    r.SPACING = 0
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    T = st.root
    repo = mkrepo(tmp_path / "repo")
    now = time.time()
    con = sqlite3.connect(T / "telemetry.db")
    con.execute("CREATE TABLE jobs (lane TEXT, ended TEXT)")
    ended = dt.datetime.fromtimestamp(now - 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    con.executemany("INSERT INTO jobs VALUES (?,?)", [(l, ended) for l, n in (("fw", 222), ("cc", 5)) for _ in range(n)])
    con.commit(); con.close()
    iso = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    (T / "METERS.md").write_text(f"fw 5h=90% at={iso}\ncc 5h=5% at={iso}\n")
    assert r.pool_yield("fw") == "share"
    assert "cc" in r.pool_fair("fw", time.time())[3]

    def brief(name):
        f = T / "queue" / f"{name}.md"
        f.write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
        os.utime(f, (time.time() - 60, time.time() - 60))

    def take(ln, fill=None):
        r.running.clear(); r.pools.active[ln] = 0
        if fill: r.pools.active.update(fill)
        t = r.take(ln)
        if t: t["file"].unlink(missing_ok=True)
        return t

    brief("b1")
    assert take("fw") is None, "an able starved peer keeps first look"
    (T / "queue" / "b1.md").unlink(missing_ok=True)
    brief("b2")
    t = take("fw", fill={"zz": 8})
    assert t and t["id"] == "b2", t
    r.pools.active.pop("zz", None)
    brief("b3")
    r.skip_yields["cc"] = "share"
    t = take("fw")
    assert t and t["id"] == "b3", t
    del r.skip_yields["cc"]
    brief("b4")
    assert take("fw") is None, "starved first look returns when the peer can start"
    (T / "queue" / "b4.md").unlink(missing_ok=True)


def test_flat_plans_yield_by_common_quota_rate_not_plan_price(swarm_stack, monkeypatch):
    lanes = {
        "dear": {**lane(model="dear/m", gateway="dear", cap=2), "pool": "dsflash", "plan_usd": 80, "reset": "daily", "budget_jobs": 1000},
        "cheap": {**lane(model="cheap/m", gateway="cheap", cap=2), "pool": "dsflash", "plan_usd": 10, "reset": "daily", "budget_jobs": 1000},
    }
    st = swarm_stack(lanes)
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    ratios = {"dear": 0.2, "cheap": 0.8}
    monkeypatch.setattr(r.pools, "quota_ratio", lambda lane, now=None: ratios[lane])
    monkeypatch.setattr(r.pools, "over_quota_target", lambda lane, now=None: ratios[lane] > 1.0)
    monkeypatch.setattr(r.pools, "window_used", lambda lane: ratios[lane])
    now = time.time()
    assert r.pool_yield_targets("cheap", now) == {"dear"}, "the lane burning ahead yields to the lower-share plan even though it costs more"
    assert "cheap" not in r.pool_yield_targets("dear", now), "a lower-share plan never yields to a cheaper plan that is already ahead"
    ratios["dear"] = 0.0
    assert "cheap" not in r.pool_yield_targets("dear", now), "even a zero-share plan never yields to a cheaper plan that is already ahead"


def test_mutual_yield_targets_never_hold_a_shared_brief_for_each_other(swarm_stack, monkeypatch, tmp_path):
    lanes = {
        "a": {**lane(model="a/m", gateway="a", cap=4), "pool": "dsflash", "reset": "daily", "budget_jobs": 1000},
        "b": {**lane(model="b/m", gateway="b", cap=4), "pool": "dsflash", "reset": "daily", "budget_jobs": 1000},
    }
    st = swarm_stack(lanes)
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r.pools, "pool_yield_targets", lambda lane, now=None: {"b"} if lane == "a" else {"a"})
    repo = mkrepo(tmp_path / "repo")
    f = st.root / "queue" / "shared.md"
    f.write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 60, time.time() - 60))
    r.running.clear(); r.pools.active.update({"a": 0, "b": 0})
    assert r.pool_yield("a") == "share" and r.pool_yield("b") == "share"
    r.skip_yields.clear()
    t = r.take("a")
    assert t and t["id"] == "shared", "a brief both lanes yield to each other must still be taken by one"
    assert r.skip_counts["starved_peers"] == 0


def test_a_box_eligible_brief_is_not_yielded_to_a_load_held_peer(swarm_stack, monkeypatch, tmp_path):
    """12-26: host load 44, boxes 16/49 busy, yet a box-eligible brief sat queued as 'held by load' because its lane yielded it to a peer the load hold would not start."""
    lanes = {
        "fw": {**lane(model="fw/m", gateway="fw", cap=6), "pool": "dsflash", "reset": "daily", "budget_jobs": 5000},
        "cc": {**lane(model="cc/m", gateway="cc", cap=4), "pool": "dsflash", "reset": "daily", "budget_jobs": 40},
    }
    st = swarm_stack(lanes, tick={"offload_load": 4, "offload_jobs": 2, "daily_usd": 10, "host_floor": 6},
                     schedule={"host_jobs": 12, "load_stop": 18, "load_resume": 14})
    r, worker = st.load("run"), st.load("swarm.core.worker")
    r.SPACING = 0
    T = st.root
    repo = mkrepo(tmp_path / "repo")
    now = time.time()
    con = sqlite3.connect(T / "telemetry.db")
    con.execute("CREATE TABLE jobs (lane TEXT, ended TEXT)")
    ended = dt.datetime.fromtimestamp(now - 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    con.executemany("INSERT INTO jobs VALUES (?,?)", [(l, ended) for l, n in (("fw", 222), ("cc", 5)) for _ in range(n)])
    con.commit(); con.close()
    iso = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    (T / "METERS.md").write_text(f"fw 5h=90% at={iso}\ncc 5h=5% at={iso}\n")
    monkeypatch.setattr(os, "getloadavg", lambda: (44.0, 44.0, 44.0))
    monkeypatch.setattr(r, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    f = T / "queue" / "b1.md"
    f.write_text(f"cwd: {repo}\nlane: any\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 60, time.time() - 60))
    r.pools.active.update({"fw": 0, "cc": 0}); r.pools.look_after.clear(); r.start_due.clear()
    assert r.host_hold("fw") and r.pool_yield("fw") == "share", "fw yields to the starved cc while the host is held"
    t = worker._claim("fw", "fw")
    assert t and t["id"] == "b1" and t["box_only"], "fw boxes the brief itself instead of yielding it to a load-held peer"
    assert "host" not in r.start_due, "the box start does not use up the host's start gap"


def test_provider_max_concurrency_clamps_eff_cap(swarm_stack):
    st = swarm_stack({"prime": {**lane(gateway="prime", model="prime/m", pool="prime", reset="daily"), "cap": 6, "provider_max_concurrency": 4, "bounds": [1, 8]}})
    r = st.load("run")
    r.pools.cap["prime"] = 6
    r.pools.R["bounds"] = {"prime": [1, 8]}
    r.pools.R["lanes"]["prime"]["provider_max_concurrency"] = 4
    assert r.pools.eff_cap("prime") == 4
    assert r.pools.slot_cap("prime") <= 4


def test_concurrency_line_without_429_marks_quota_and_conc(swarm_stack, monkeypatch):
    st = swarm_stack({"prime": {**lane(gateway="prime", model="prime/m", tool="opencode"), "pool": "prime", "reset": "daily"}})
    r = st.load("run")
    for d in ("paused", "backoff", "hold_causes", "conc_backoff", "held_at"):
        monkeypatch.setattr(r.pools, d, {})
    line = ('timestamp=2026-12-24T00:00:00Z level=ERROR run=prime-job service=opencode session=ses_0123456789abcdefghij '
            'message="stream error" providerID=prime modelID=prime/m '
            'error.error="AI_APICallError: Too many concurrent requests for this model (limit: 4). Try again shortly."')
    task = {"id": "p1"}
    got = r.quota_check(task, "prime", line, 1, "prime/prime/m")
    assert got is True
    assert task.get("conc") is True
    assert "Too many concurrent" in (task.get("quota_line") or "")
