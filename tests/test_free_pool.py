"""The free pool: derived membership, paid lanes deferring public work to it, and share balance among its lanes."""
import os
import time

import pytest

from conftest import lane, mkrepo


def _brief(st, name, repo, want="any", age=60, extra=""):
    f = st.root / "queue" / f"{name}.md"
    f.write_text(f"cwd: {repo}\nlane: {want}\n{extra}Do the thing and test it.\n")
    when = time.time() - age
    os.utime(f, (when, when))
    return f


def _run(st, monkeypatch, **active):
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r, "live_ok", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "live_ok", lambda *a, **k: False)
    for k, v in active.items():
        r.pools.active[k] = v
    return r


def test_free_pool_membership_is_derived_and_named_pools_stay(swarm_stack):
    st = swarm_stack({
        "prime": lane(model="prime/m", gateway="prime", cap=1, pool="prime", reset="daily", billing="plan"),
        "primepaid": lane(model="prime/m", gateway="primepaid", cap=1, pool="prime", reset="daily", billing="plan"),
        "hy4free": lane(model="hy/m", gateway="hy4", cap=1, billing="free"),
        "mimofree": lane(model="mimo/m", gateway="mimo", cap=1, cost="free"),
        "otherfree": lane(model="o/m", gateway="o", cap=1, billing="free", pool="other", reset="daily"),
    })
    r = st.load("run")
    assert set(r.pool_members("prime")) == {"prime", "primepaid"}
    assert set(r.pool_members("free")) == {"hy4free", "mimofree", "otherfree"}
    assert set(r.pool_members("other")) == {"otherfree"}, "a lane's own pool setting keeps its meaning"


def test_a_paid_lane_leaves_a_public_any_brief_to_an_open_free_lane(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"paid": lane(model="p/m", gateway="p", cap=2, billing="plan"),
                      "fr": lane(model="f/m", gateway="f", cap=2, billing="free")},
                     repos={"public": [str(repo)]})
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo)
    assert r.take("paid") is None, "the paid lane defers its public any brief to the open free lane"
    t = r.take("fr")
    assert t and t["id"] == "b1"


def test_a_paid_lane_takes_when_every_free_lane_cannot_start(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({
        "paid": lane(model="p/m", gateway="p", cap=2, billing="plan"),
        "held": lane(model="h/m", gateway="h", cap=2, billing="free"),
        "full": lane(model="u/m", gateway="u", cap=1, billing="free"),
        "boxed": lane(model="b/m", gateway="b", cap=2, billing="free", boxes_only=True),
        "off": lane(model="o/m", gateway="o", cap=2, billing="free", any=False),
    }, repos={"public": [str(repo)]})
    r = _run(st, monkeypatch, full=1)
    r.pools.paused["held"] = time.time() + 3600
    _brief(st, "b1", repo)
    t = r.take("paid")
    assert t and t["id"] == "b1", "held, full, boxes_only without a box and any:false lanes cannot hold up public work"


def test_a_boxes_only_free_lane_does_not_hold_up_a_brief_no_box_can_run(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({
        "paid": lane(model="p/m", gateway="p", cap=2, billing="plan"),
        "boxed": lane(model="b/m", gateway="b", cap=2, billing="free", boxes_only=True),
    }, repos={"public": [str(repo)]})
    r = _run(st, monkeypatch)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    _brief(st, "b1", repo, extra="where: host\nhost_why: needs the gpu\n")
    t = r.take("paid")
    assert t and t["id"] == "b1", "a boxes_only lane cannot start a brief that may not go to a box"


def test_a_paid_lane_takes_a_private_brief_at_once(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"paid": lane(model="p/m", gateway="p", cap=2, billing="plan"),
                      "pubfree": lane(model="f/m", gateway="f", cap=2, billing="free", privacy="public")})
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo)
    t = r.take("paid")
    assert t and t["id"] == "b1", "only public work is deferred; a private brief goes to the paid lane at once"


def test_a_paid_lane_takes_a_brief_older_than_30_minutes(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"paid": lane(model="p/m", gateway="p", cap=2, billing="plan"),
                      "fr": lane(model="f/m", gateway="f", cap=2, billing="free")},
                     repos={"public": [str(repo)]})
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo, age=1900)
    t = r.take("paid")
    assert t and t["id"] == "b1"


def test_defer_to_empty_switches_deferring_off(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"paid": lane(model="p/m", gateway="p", cap=2, billing="plan", defer_to=""),
                      "fr": lane(model="f/m", gateway="f", cap=2, billing="free")},
                     repos={"public": [str(repo)]})
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo)
    t = r.take("paid")
    assert t and t["id"] == "b1", "an explicit empty defer_to turns deferring off"


def test_the_less_busy_free_lane_wins_and_a_tie_does_not_deadlock(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"busy": lane(model="b/m", gateway="b", cap=2, billing="free"),
                      "idle": lane(model="i/m", gateway="i", cap=2, billing="free")},
                     repos={"public": [str(repo)]})
    r = _run(st, monkeypatch, busy=1)
    _brief(st, "b1", repo)
    assert r.take("busy") is None, "the busier free lane leaves the brief to the less busy open one"
    t = r.take("idle")
    assert t and t["id"] == "b1"
    r.running.clear()
    _brief(st, "b2", repo, age=130)
    t = r.take("busy")
    assert t and t["id"] == "b2", "after 120 s the brief is no longer left for balance"

    st2 = swarm_stack({"a": lane(model="a/m", gateway="a", cap=2, billing="free"),
                       "b": lane(model="b/m", gateway="b", cap=2, billing="free")},
                      repos={"public": [str(repo)]})
    r2 = _run(st2, monkeypatch, a=1, b=1)
    _brief(st2, "tie", repo)
    t = r2.take("a")
    assert t and t["id"] == "tie", "a tie on running/cap share takes the brief, no deadlock"


def test_lane_free_with_a_private_repo_never_reaches_a_public_only_lane(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({
        "pubfree": lane(model="p/m", gateway="p", cap=2, billing="free", privacy="public"),
        "anyfree": lane(model="a/m", gateway="a", cap=2, billing="free", privacy="any"),
        "paid": lane(model="pay/m", gateway="pay", cap=2, billing="plan", privacy="any"),
    })
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo, want="free")
    assert r.take("pubfree") is None, "a public-only free lane never takes a private repo, even through lane: free"
    assert r.take("paid") is None, "a brief pinned to the free pool stays in the free pool"
    t = r.take("anyfree")
    assert t and t["id"] == "b1"


def test_a_named_pool_still_gets_the_brief_when_its_member_defers_to_the_free_pool(swarm_stack, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    st = swarm_stack({"paid": lane(model="p/m", gateway="p", cap=2, billing="plan", defer_to="named"),
                      "member": lane(model="m/m", gateway="m", cap=2, billing="plan", pool="named", reset="daily"),
                      "fr": lane(model="f/m", gateway="f", cap=2, billing="free")},
                     repos={"public": [str(repo)]})
    r = _run(st, monkeypatch)
    _brief(st, "b1", repo)
    assert r.take("paid") is None, "the member's own hand-over to the free pool does not make its pool look closed"
    t = r.take("fr")
    assert t and t["id"] == "b1"
