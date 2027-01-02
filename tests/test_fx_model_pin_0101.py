"""A `model:` line no eligible lane serves pins a brief no lane can claim: fill never stamps one, and a requeue drops it."""
import re, sys, os
from conftest import REPO, commit, lane, mkrepo

LANES = {
    "commandcode": lane(cap=1),
    "rvonly": lane(tool="hamster", model="particle-ai/particle-1", gateway="hamster", cap=8, only="rv", keep_pins="wait"),
}


def _repos(tmp_path):
    out = []
    for c in "ab":
        r = mkrepo(tmp_path / f"repo-{c}")
        commit(r, "recent touch", __import__("time").time() - 60)
        out.append(r)
    return out


def test_a_brief_no_lane_can_claim_is_refused_everywhere(swarm_stack, tmp_path):
    """The finding: a sec brief pinned `model: particle-ai/particle-1` with lane any has only the rv-only hamster in its family, so no lane takes it."""
    from swarm.core import brief as _b
    repos = _repos(tmp_path)
    st = swarm_stack(LANES, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                     fill={"skip": []}, landing={"auto": [str(r) for r in repos]}, kinds={"build": list(LANES), "review": list(LANES)})
    f = st.root / "queue" / "sec-repo-a.md"
    f.write_text(f"cwd: {repos[0]}\nlane: any\nmodel: particle-ai/particle-1\nSecurity pass.\n")
    run = st.load("run")
    text = f.read_text(); headers, body = _b.parse_headers(text); opts = _b.options(headers)
    takes = {}
    for name in LANES:
        why = run.lane_refuses_brief(name, f.stem, headers.get("lane", "any"), headers["cwd"], body, opts, f.stem.startswith("rv"), 1, 100)
        takes[name] = why or "take"
    assert "take" not in takes.values(), takes   # no lane can claim the pinned brief
    assert run.take("commandcode") is None and run.take("rvonly") is None
    # without the model line the build lane takes it
    f.write_text(f"cwd: {repos[0]}\nlane: any\nSecurity pass.\n")
    run2 = st.load("run")
    headers2, body2 = _b.parse_headers(f.read_text()); opts2 = _b.options(headers2)
    why2 = run2.lane_refuses_brief("commandcode", f.stem, headers2.get("lane", "any"), headers2["cwd"], body2, opts2, f.stem.startswith("rv"), 1, 100)
    assert not why2, why2


def test_drop_unserved_model_keeps_a_served_pin_and_drops_an_unserved_one():
    from swarm import ops_loop
    lanes = {"hamster": {"model": "particle-ai/particle-1", "only": "rv", "cap": 8},
             "commandcode": {"model": "cc/model", "cap": 1}}
    conf = {"lanes": lanes}
    sec = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nSecurity pass.\n"
    assert ops_loop.drop_unserved_model(sec, "sec-wren-cont", conf) == "cwd: /r\nlane: any\nSecurity pass.\n"
    rv = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nReview.\n"
    assert ops_loop.drop_unserved_model(rv, "rv-sec-wren-cont", conf) == rv   # the rv-only hamster serves a review
    served = "cwd: /r\nlane: any\nmodel: cc/model\nBuild.\n"
    assert ops_loop.drop_unserved_model(served, "build-x-cont", conf) == served


def test_no_queued_sweep_brief_is_unclaimable(swarm_stack, tmp_path):
    """Detector: after a fill pass over lanes whose only particle family is rv-only, every queued brief some lane can claim."""
    import subprocess
    from conftest import REPO
    from swarm.core import brief as _b
    repos = []
    for c in "ab":
        r = mkrepo(tmp_path / f"repo-{c}")
        commit(r, "recent touch", __import__("time").time() - 60)
        repos.append(r)
    lanes = {"rvonly": lane(tool="hamster", model="particle-ai/particle-1", gateway="hamster", cap=8, only="rv", keep_pins="wait"),
             "commandcode": lane(cap=1, model="cc/model")}
    st = swarm_stack(lanes, repos={"public": [r.name for r in repos], "workspace": str(tmp_path) + "/"},
                     fill={"skip": []}, landing={"auto": [str(r) for r in repos]}, kinds={"build": list(lanes), "review": list(lanes)})
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    env.pop("SWARM_SWEEP_DUE", None)
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1"], cwd=REPO, env=env, capture_output=True, text=True, timeout=90)
    queued = sorted((st.root / "queue").glob("*.md"))
    assert queued, p.stdout + p.stderr
    run = st.load("run")
    bad = []
    for f in (st.root / "queue").glob("*.md"):
        text = f.read_text(); headers, body = _b.parse_headers(text); opts = _b.options(headers)
        claimable = any(not run.lane_refuses_brief(n, f.stem, headers.get("lane", "any"), headers["cwd"], body, opts, f.stem.startswith("rv"), 1, 100)
                        for n in lanes)
        if not claimable: bad.append(f.name)
    assert not bad, f"briefs no lane can claim: {bad}"


def test_comma_list_only_checks_the_brief_kind(monkeypatch):
    """A comma-list `only` names brief types (build/review/scan/plan), the same types wrong_type reads: a sec sweep is a review brief."""
    from swarm.core.claim import model_served
    from swarm import ops_loop
    lanes = {"sweeper": {"model": "cc/model", "only": "review,plan", "cap": 1}}
    assert model_served(lanes, "sec", "cc/model")
    assert model_served(lanes, "hunt", "cc/model")
    assert model_served(lanes, "rv", "cc/model")
    assert not model_served(lanes, "build", "cc/model")
    assert not model_served(lanes, "docs", "cc/model")
    sec = "cwd: /r\nlane: any\nmodel: cc/model\nSecurity pass.\n"
    assert ops_loop.drop_unserved_model(sec, "sec-x-cont", {"lanes": lanes}) == sec
    build = "cwd: /r\nlane: any\nmodel: cc/model\nBuild.\n"
    assert ops_loop.drop_unserved_model(build, "build-x-cont", {"lanes": lanes}) == "cwd: /r\nlane: any\nBuild.\n"
    rvbuild = {"sweeper": {"model": "cc/model", "only": "rv,build", "cap": 1}}
    assert not model_served(rvbuild, "rv", "cc/model")
    assert model_served(rvbuild, "build", "cc/model")
    assert not model_served(rvbuild, "sec", "cc/model")
    from swarm import fill
    monkeypatch.setattr(fill, "CONF", {"lanes": lanes})
    assert fill._model_served("sec", "cc/model")
    assert not fill._model_served("build", "cc/model")


def test_model_served_reads_pool_models_tiers_and_provider_prefix(monkeypatch):
    """A served pin whose model comes from a tier (with the provider prefix filled in) is kept, not over-dropped."""
    from swarm.core.claim import model_served
    from swarm import ops_loop
    lanes = {"tiered": {"model": "particle-ai/base", "gateway": "hamster", "only": "rv", "cap": 8,
                        "tiers": {"priority": 5, "normal": [{"model": "particle-1"}]}},
             "prefixed": {"model": "base", "gateway": "cc", "cap": 1,
                          "tiers": {"priority": 5, "normal": [{"model": "cc/cc-model"}]}}}
    assert model_served(lanes, "rv", "particle-ai/particle-1")
    assert not model_served(lanes, "sec", "particle-ai/particle-1")
    assert model_served(lanes, "build", "cc/cc-model")
    rv = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nReview.\n"
    assert ops_loop.drop_unserved_model(rv, "rv-sec-x-cont", {"lanes": lanes}) == rv
    sec = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nSecurity pass.\n"
    assert ops_loop.drop_unserved_model(sec, "sec-x-cont", {"lanes": lanes}) == "cwd: /r\nlane: any\nSecurity pass.\n"
    from swarm import fill
    monkeypatch.setattr(fill, "CONF", {"lanes": lanes})
    assert fill._model_served("rv", "particle-ai/particle-1")
    assert not fill._model_served("sec", "particle-ai/particle-1")


def test_the_brief_text_and_tid_decide_a_comma_list_only(monkeypatch):
    """A comma-list `only` is read from the brief itself, as wrong_type reads it at claim time: a scan-text docs brief and a frame:scan brief are not build, and review text is review whatever the id prefix says; a queued audit brief (its `Audit:` line read as a header) is build."""
    from swarm.core.claim import model_served
    from swarm import fill, ops_loop
    review = {"sweeper": {"model": "cc/model", "only": "review,plan", "cap": 1}}
    build = {"sweeper": {"model": "cc/model", "only": "build,plan", "cap": 1}}
    docs = "cwd: /r\nlane: any\nmodel: cc/model\nScan the repo for outdated commands and list every drift.\n"
    assert not model_served(build, "docs", "cc/model", tid="docs-r-cont", text=docs)
    assert ops_loop.drop_unserved_model(docs, "docs-r-cont", {"lanes": build}) == "cwd: /r\nlane: any\nScan the repo for outdated commands and list every drift.\n"
    fx = "cwd: /r\nlane: any\nmodel: cc/model\nReview the diff and check the tests.\n"
    assert model_served(review, "fx", "cc/model", tid="fx-123-cont", text=fx)
    assert not model_served(build, "fx", "cc/model", tid="fx-123-cont", text=fx)
    assert ops_loop.drop_unserved_model(fx, "fx-123-cont", {"lanes": review}) == fx
    frame = "cwd: /r\nlane: any\nmodel: cc/model\nframe: scan\nFix x.py.\n"
    assert not model_served(build, "misc", "cc/model", tid="misc-r-cont", text=frame)
    assert ops_loop.drop_unserved_model(frame, "misc-r-cont", {"lanes": build}) == "cwd: /r\nlane: any\nframe: scan\nFix x.py.\n"
    audit = "cwd: /r\nlane: any\nmodel: cc/model\nAudit: take one module and reproduce a defect.\n"
    assert model_served(build, "audit", "cc/model", tid="audit-r-cont", text=audit)
    assert not model_served(review, "audit", "cc/model", tid="audit-r-cont", text=audit)
    monkeypatch.setattr(fill, "CONF", {"lanes": review})
    assert fill._model_served("fx", "cc/model", tid="fx-123-cont", text=fx)
    assert not fill._model_served("docs", "cc/model", tid="docs-r-cont", text=docs)


def test_a_tier_only_lane_without_a_base_model_serves_its_tier_pin():
    """pool_models needs a `model` key: a lane carrying only fully-qualified tier models still serves its tier pin instead of falling back to a tier-less list and over-dropping it."""
    from swarm.core.claim import model_served
    from swarm import ops_loop
    lanes = {"tiered": {"only": "rv", "cap": 8, "tiers": {"normal": [{"model": "particle-ai/particle-1"}]}}}
    assert model_served(lanes, "rv", "particle-ai/particle-1")
    assert not model_served(lanes, "sec", "particle-ai/particle-1")
    rv = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nReview.\n"
    assert ops_loop.drop_unserved_model(rv, "rv-x-cont", {"lanes": lanes}) == rv
    sec = "cwd: /r\nlane: any\nmodel: particle-ai/particle-1\nSecurity pass.\n"
    assert ops_loop.drop_unserved_model(sec, "sec-x-cont", {"lanes": lanes}) == "cwd: /r\nlane: any\nSecurity pass.\n"


def test_lane_takes_still_checks_only_when_the_tool_check_fails(monkeypatch):
    """When tools.of raises, fill must not wave an rv-only (or comma-list) lane through for a sweep it cannot take."""
    from swarm.core import tools
    from swarm import fill
    def boom(L): raise RuntimeError("tool check failed")
    monkeypatch.setattr(tools, "of", boom)
    monkeypatch.setattr(fill, "CONF", {"repos": {}, "lanes": {
        "rvonly": {"model": "m", "cap": 8, "only": "rv"},
        "cc": {"model": "m", "cap": 1},
        "revcomma": {"model": "m", "cap": 1, "only": "review,plan"}}})
    assert not fill._lane_takes("sec", "/tmp/repo", "rvonly")
    assert fill._lane_takes("sec", "/tmp/repo", "cc")
    assert fill._lane_takes("sec", "/tmp/repo", "revcomma")
    assert not fill._lane_takes("build", "/tmp/repo", "revcomma")
