"""Fireworks session affinity: a job's requests carry one stable x-session-affinity id so Fireworks pins
the job's turns to one replica and its prompt cache stops being re-sent uncached (docs.fireworks.ai prompt caching)."""
import json
from types import SimpleNamespace

from swarm.core import pools

FW = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex",
      "gateway": "fireworks", "base_url": "https://api.fireworks.ai/inference/v1", "key": "/k/fw.key"}


def _fake_run(monkeypatch):
    f = SimpleNamespace(zdr_lane=lambda L: False, zdr_headers=lambda L: {}, pool_key=lambda L: "sk-fw",
                        zdr_env=lambda L: {}, gateway_conf=lambda: ("http://gw", "/k/gw.key"))
    monkeypatch.setattr(pools, "_run", f)


def _opts(env):
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    return cfg["provider"]["fireworks"]["options"]


def test_a_fireworks_job_pins_one_replica_per_job(monkeypatch):
    _fake_run(monkeypatch)
    env = pools.pool_env_attempt(FW, None, tid="b1")
    assert _opts(env)["headers"] == {"x-session-affinity": "b1"}
    again = pools.pool_env_attempt(FW, None, tid="b1")
    assert _opts(again)["headers"] == _opts(env)["headers"]


def test_retries_and_continuations_keep_the_jobs_session_id(monkeypatch):
    _fake_run(monkeypatch)
    for tid, want in (("b1-cont", "b1"), ("b1-retry", "b1"), ("rv-b1-rq", "rv-b1"),
                      ("b1-rq2", "b1"), ("b1-again", "b1"), ("b1-again2", "b1"), ("b1-r2", "b1")):
        env = pools.pool_env_attempt(FW, None, tid=tid)
        assert _opts(env)["headers"]["x-session-affinity"] == want, tid
    env = pools.pool_env_attempt(FW, None, tid="b2")
    assert _opts(env)["headers"]["x-session-affinity"] == "b2"


def test_other_jobs_get_their_own_replica(monkeypatch):
    _fake_run(monkeypatch)
    one = pools.pool_env_attempt(FW, None, tid="b1")["OPENCODE_CONFIG_CONTENT"]
    two = pools.pool_env_attempt(FW, None, tid="b2")["OPENCODE_CONFIG_CONTENT"]
    assert json.loads(one)["provider"]["fireworks"]["options"]["headers"]["x-session-affinity"] != \
           json.loads(two)["provider"]["fireworks"]["options"]["headers"]["x-session-affinity"]


def test_without_a_job_id_no_session_header_is_sent(monkeypatch):
    _fake_run(monkeypatch)
    env = pools.pool_env_attempt(FW, None)
    assert "headers" not in _opts(env)
    fe = pools.pool_env(FW)
    assert "headers" not in json.loads(fe["OPENCODE_CONFIG_CONTENT"])["provider"]["fireworks"]["options"]


def test_only_the_fireworks_lane_is_pinned(monkeypatch):
    _fake_run(monkeypatch)
    cc = {"model": "commandcode/deepseek-v4.1-flash", "gateway": "cc",
          "base_url": "https://api.commandcode.ai/provider/v1", "key": "/k/cc.key"}
    env = pools.pool_env_attempt(cc, None, tid="b1")
    opts = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["commandcode"]["options"]
    assert "x-session-affinity" not in opts.get("headers", {})
    omp = {"model": "omp/deepseek/deepseek-v4.1-flash", "gateway": "omp", "base_url": "https://api.omp.ai/v1", "key": "/k/omp.key"}
    env = pools.pool_env_attempt(omp, None, tid="b1")
    opts = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["omp"]["options"]
    assert "x-session-affinity" not in opts.get("headers", {})


def test_a_lane_through_the_local_gateway_carries_no_provider_header(monkeypatch):
    _fake_run(monkeypatch)
    gw = {**FW, "via_gateway": True}
    env = pools.pool_env_attempt(gw, None, tid="b1")
    opts = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["fireworks"]["options"]
    assert "x-session-affinity" not in opts.get("headers", {})
