"""Config/env off-switch for ops_loop auto-generated briefs (selfcheck, fixf)."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from swarm import ops_loop


def test_auto_brief_off_via_env_and_config(monkeypatch):
    monkeypatch.delenv("SWARM_AUTO_BRIEFS_OFF", raising=False)
    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {}})
    assert ops_loop._auto_brief_off("fixf") and ops_loop._auto_brief_off("selfcheck")   # opt-in

    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {"self_fix": True}})
    assert not ops_loop._auto_brief_off("fixf")
    assert not ops_loop._auto_brief_off("selfcheck")

    monkeypatch.setattr(ops_loop.routing, "load", lambda: {"tick": {"self_fix": True, "auto_briefs_off": ["fixf"]}})
    assert ops_loop._auto_brief_off("fixf")
    assert not ops_loop._auto_brief_off("selfcheck")
    assert ops_loop.failure_fixes({}) == "fixf auto-briefs off"

    monkeypatch.setenv("SWARM_AUTO_BRIEFS_OFF", "selfcheck")
    assert ops_loop._auto_brief_off("selfcheck")
    assert ops_loop._self_improve({}) == "selfcheck auto-briefs off"
