"""delivery_first must end when a candidate lane's own checks ask it again (over_go asks the Go lane)."""
from swarm.core import claim, pools


def test_delivery_first_reentry_ends(monkeypatch):
    monkeypatch.setattr(pools, "LANES", {"plan": (), "go": (), "box": ()})
    monkeypatch.setattr(claim, "delivery_brief", lambda lane, *a: lane == "box")
    asked = []
    def ready(q, tid, *a):
        asked.append(q)
        return not claim.delivery_first("go", tid, *a)   # the inner ask, as over_go makes it
    monkeypatch.setattr(claim, "_delivery_ready", ready)
    args = ("any", "/r", "", {}, False, 0, 0)
    assert claim.delivery_first("plan", "t1", *args) == "go"
    assert asked == ["go"]
    assert claim.delivery_first("plan", "t1", *args) == "go"   # the guard is released


def test_over_go_delivery_recursion_real(swarm_stack, tmp_path, monkeypatch):
    """over_go asks the Go lane, whose delivery_first ask re-enters through the sandbox lane's own checks:
    the real claim._delivery_ready / lane_refuses_brief / pools.over_go, nothing of the three stubbed."""
    from conftest import lane as _lane, mkrepo as _mkrepo, point_root as _point, healthy_host as _healthy
    repo = _mkrepo(tmp_path / "repo-deliv")
    st = swarm_stack({
        "go": {**_lane(model="go/gpt", gateway="go", cap=2, pool="p", plan_usd=20, budget_jobs=4, reset="rolling:18000", privacy="any")},
        "plan": {**_lane(model="fw/m", gateway="fw", cap=4, pool="p", plan_usd=5, budget_jobs=4, reset="rolling:18000", privacy="any")},
        "sb": {**_lane(tool="hamster", model="h/m", gateway="h", cap=4, pool="p", plan_usd=5, sandbox=True, reset="rolling:18000", budget_jobs=4, privacy="any")},
    }, quota={"go_stop_percent": {}, "go_plan_gateways": ["go"]},
       repos={"public": [str(repo)], "safe": [], "private": [], "shared_dirs": []})
    run = st.load("run"); root = st.root
    _point(root, run); _healthy(monkeypatch, run)
    import swarm.core.pools as pools, swarm.core.claim as claim
    monkeypatch.setattr(run, "api_key", lambda path="~/secrets/a.key": "testkey")
    monkeypatch.setattr(run.pools, "api_key", lambda path="~/secrets/a.key": "testkey")
    import swarm.boxes.hamster as _hb
    monkeypatch.setattr(_hb, "connected", lambda cwd: ("repo", "url"))
    body = "Do the work and test it."
    run.pools.active["plan"] = 2; run.pools.active["go"] = 0; run.pools.active["sb"] = 1
    assert pools.over_go("plan", "og", "any", str(repo), body, {}, False, 1, 60) is True
    assert claim._delivery_ready("sb", "og", "any", str(repo), body, {}, False, 1, 60) is False
    assert claim.lane_refuses_brief("plan", "og", "any", str(repo), body, {}, False, 1, 60) == "over twice Go"
