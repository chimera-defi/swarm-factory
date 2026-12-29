"""12-29 rook: under a host load hold a box-eligible brief pinned to a lane no box can take stayed queued
while boxes were idle ('held: host load 20, boxes 12/49 busy, 9 box eligible'); the floor pass now relanes it
to any so a boxing lane starts it on a box, host floor slots stay for host-only work."""
import os
import time

from conftest import lane, mkrepo

from swarm.core import worker


def test_a_box_denied_lanes_pinned_box_eligible_brief_goes_to_a_box_during_a_host_hold(swarm_stack, tmp_path, monkeypatch):
    lanes = {
        "denied": lane(tool="opencode", model="h/m", gateway="h", cap=4, privacy="any", keep_pins="always",
                       key="/nonexistent", base_url="https://api.example.test", offload_key=False),
        "boxer": lane(tool="opencode", model="b/m", gateway="g", cap=4, privacy="any"),
    }
    st = swarm_stack(lanes, tick={"offload_load": 4, "offload_jobs": 99, "host_floor": 3},
                     schedule={"host_jobs": 12, "load_stop": 18, "load_resume": 14},
                     sandbox={"provider": ["agent37"]})
    r, w = st.load("run"), st.load("swarm.core.worker")
    r.SPACING = 0
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(os, "getloadavg", lambda: (20.0, 20.0, 20.0))
    monkeypatch.setattr(r, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    assert r.box_block_reason("denied") and not r.box_block_reason("boxer")
    f = st.root / "queue" / "b1.md"
    f.write_text(f"cwd: {repo}\nlane: denied\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 700,) * 2)
    r.active.update(denied=0, boxer=0); r.look_after.clear(); r.start_due.clear(); r.HOST.clear()
    assert r.host_hold("denied") and r.host_floor() and not r.host_full()
    assert w._claim("denied", "h") is None, "the hold stands on the denied lane itself"
    text = f.read_text()
    assert "lane: any" in text, "the hold relanes the pinned box-eligible brief to any instead of holding it"
    t = w._claim("boxer", "g")
    assert t and t["id"] == "b1" and t["box_only"], "a free box starts the box-eligible brief during the host hold"
    assert "host" not in r.start_due, "the box start does not use up the host start gap"
