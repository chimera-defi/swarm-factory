"""A held lane (quota spent, or host-load hold) keeps no spare share: its idle slots stay lent, so a lane at cap
with a runnable brief borrows them inside the fixed total instead of leaving the job queued."""
import time

from conftest import lane, write_routing


def test_a_spent_or_host_held_lane_lends_its_idle_spare(swarm_stack, monkeypatch):
    lanes = {"a": lane(tool="opencode", model="m/a", gateway="ga", cap=4),
             "k": lane(tool="opencode", model="m/k", gateway="gk", cap=4)}
    st = swarm_stack(lanes, schedule={"total": 8}, bounds={"a": [0, 8], "k": [0, 8]})
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda lane=None: True)
    r.active.update({"a": 4, "k": 0})
    r.cap.update({"a": 4, "k": 4})

    # quota spent: lane k cannot start a brief, so its idle spare must be lent, not kept for it
    monkeypatch.setattr(r.pools, "used_up", lambda M, k=None: k == "k")
    assert r.wants_slot("k", time.time()) is False, "a quota-spent lane wants no slot"
    assert r.slot_cap("a") == 8, "the healthy lane borrows the spent lane's idle spare"

    # host-load hold stops k from starting host work the same way
    monkeypatch.setattr(r.pools, "used_up", lambda M, k=None: False)
    monkeypatch.setattr(r, "host_hold", lambda l: l == "k")
    assert r.wants_slot("k", time.time()) is False, "a host-load-held lane wants no slot"
    assert r.slot_cap("a") == 8, "the healthy lane borrows the held lane's idle spare while it cannot start"

    # the moment k can start again its share goes back
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    assert r.wants_slot("k", time.time()) is True
    assert r.slot_cap("a") == 4, "the spare goes back to its owner as soon as it may start work again"
