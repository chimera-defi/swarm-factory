"""Lane `limit` is opt-in: absent keeps OpenCode's custom model at zero context, configured adds context and output."""
import json
from types import SimpleNamespace
from conftest import lane
from swarm.core import pools


def test_model_limit_is_opt_in_and_reaches_custom_provider_models(monkeypatch):
    monkeypatch.setattr(pools, "_run", SimpleNamespace(zdr_lane=lambda L: False, zdr_headers=lambda L: {}))
    L = lane(model="fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex",
             models=["fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"],
             base_url="http://127.0.0.1:9/v1", key="/tmp/k", options={"reasoningEffort": "low"})
    mid = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"
    off = pools.pool_config(L)
    assert off["provider"]["fireworks"]["models"][mid] == {"options": {"reasoningEffort": "low"}}
    for bad in ({"context": 0, "output": 100}, {"context": True, "output": 100}, {"context": 100}, {}):
        assert "limit" not in pools.pool_config({**L, "limit": bad})["provider"]["fireworks"]["models"][mid]
    on = pools.pool_config({**L, "limit": {"context": 1048576, "output": 384000}})
    assert on["provider"]["fireworks"]["models"][mid] == {"options": {"reasoningEffort": "low"}, "limit": {"context": 1048576, "output": 384000}}
