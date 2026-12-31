"""A timed-out run (rc=124) whose log ends on a quoted plain free-limit error is a timeout, not a lane free-limit hold."""
from conftest import lane


def test_timed_out_run_quoting_free_limit_does_not_hold_the_lane(swarm_stack):
    st = swarm_stack({"free": lane(tool="opencode", model="opencode/deepseek-v4.1-flash-free", gateway="zen-free", cap=1, cost="free")})
    r = st.load("run")
    task = {"id": "t124"}
    assert not r.quota_check(task, "free", "Error: Free usage limit reached.\n", 124, "opencode/deepseek-v4.1-flash-free")
    assert "quota_line" not in task and "lane_hold" not in task
    assert not r.pools.hold_causes.get("free")


def test_real_provider_free_limit_line_still_counts_on_timeout_and_failure(swarm_stack):
    st = swarm_stack({"free": lane(tool="opencode", model="opencode/deepseek-v4.1-flash-free", gateway="zen-free", cap=1, cost="free")})
    r = st.load("run")
    real = ('timestamp=2026-12-28T05:44:16.209Z level=ERROR run=e633e69b message="stream error" providerID=opencode '
            'modelID=deepseek-v4.1-flash-free error.error="AI_APICallError: Free usage limit reached."')
    assert r.free_limit_line(real, "free", "opencode/deepseek-v4.1-flash-free", 124)
    assert r.free_limit_line("Error: Free usage limit reached.\n", "free", "opencode/deepseek-v4.1-flash-free", 1)
    plain = {"id": "plain"}
    assert r.quota_check(plain, "free", "Error: Free usage limit reached.\n", 1, "opencode/deepseek-v4.1-flash-free")
    assert plain.get("quota_line")
