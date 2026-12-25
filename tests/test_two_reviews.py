"""The config's `review` block: two reviews that must both say land, and a reviewer on another model than the build."""
import json, os, subprocess, time

import pytest

import swarm.core.config as config
from conftest import git, lane, mkrepo, point_root
from test_reviewed_commit import repo   # noqa: F401  (fixture: a reviewed branch and its verdict logs)


def _rule(monkeypatch, two=False, other=False):
    monkeypatch.setattr(config, "review_rule", lambda: (two, other))


def test_with_two_reviews_both_must_say_land(repo, monkeypatch):   # noqa: F811
    tip = repo.g("rev-parse", "lane/a-1-swarm")
    assert repo.ready() == ("READY", ""), "one review is the default"
    _rule(monkeypatch, two=True)
    assert repo.ready() == ("READY", ""), "reviewed before the setting was on: nothing to wait for"
    (repo.root / "queue" / "rv2-a-1.md").write_text("cwd: /x\nlane: any\nReview.\n")
    assert repo.ready() == ("", "waits for its second review")
    repo.review("rv2-a-1", tip, "drop - loses data"); assert repo.ready() == ("", "a reviewer said drop")
    repo.review("rv2-a-1", tip); assert repo.ready() == ("READY", "")
    late = repo.commit("h", "a fix\n"); assert repo.ready()[0] == "", "a changed branch is reviewed again"
    repo.review("rv-a-1-rq", late); assert repo.ready() == ("READY", ""), "one fresh review covers the change"


@pytest.fixture
def runner(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="p/one"), "b": lane(model="p/two"), "c": lane(model="p/two")})
    import run
    point_root(st.root, run)
    r = mkrepo(tmp_path / "repo")
    git(r, "checkout", "-q", "-b", "lane/x-swarm"); (r / "n.py").write_text("n = 1\n"); git(r, "add", "n.py"); git(r, "commit", "-qm", "n")   # stays on the branch, as a job's worktree does
    (st.root / "STATUS.tsv").write_text("12:00Z\ta\tx\tok\tcommits=1\t2026-12-23T12:00Z\n")
    return run, st.root, r


def test_the_second_review_is_queued_and_runs_after_the_first_verdict(runner, monkeypatch):
    run, root, r = runner
    _rule(monkeypatch, two=True)
    assert run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == ["rv-x.md", "rv2-x.md"]
    assert not run.queue_branch_review("x", str(r), "lane/x-swarm", str(r)), "only once"
    (root / "out" / "rv-x.a.log").write_text("VERDICT: land\n")
    body = (root / "queue" / "rv2-x.md").read_text()
    assert run.skip_reason("rv2-x", str(r), body) is None
    assert run.skip_reason("rv-x", str(r), body) == "review verdict already exists"
    _rule(monkeypatch)
    assert run.skip_reason("rv2-x", str(r), body) == "review verdict already exists", "one review: the first verdict ends it"


def test_a_reviewer_uses_another_model_but_never_starves(runner, monkeypatch):
    run, root, r = runner
    assert not run.same_model("rv-x", "a"), "off by default"
    _rule(monkeypatch, other=True)
    assert run.same_model("rv-x", "a") and not run.same_model("rv-x", "b")
    assert not run.same_model("x", "a"), "builds are not touched"
    run.reviews._review_lane["rv-x"] = "b"
    assert not run.same_model("rv2-x", "c"), "every model is used: any lane may take it"
    run.reviews._review_lane.clear()
    assert not run.same_model("rv-x", "a", age=6 * 3600 + 1)
    run.pools.cap.update(b=0, c=0)
    assert not run.same_model("rv-x", "a"), "no other lane is on"


def test_the_review_block_is_checked():
    base = {"lanes": {}, "kinds": {}, "repos": dict.fromkeys(("workspace", "public", "safe", "private", "shared_dirs"), []), "quota": {}, "schedule": {"total": 1}}
    bad = lambda r: any("review must be" in e for e in config.validate({**base, "review": r}))
    assert not bad({"count": 2, "other_model": True}) and not bad({})
    assert bad({"count": 3}) and bad({"count": True}) and bad({"other_model": "yes"}) and bad([])


def test_a_claim_gives_the_review_to_the_other_model(runner, monkeypatch):
    run, root, r = runner
    _rule(monkeypatch, other=True)
    f = root / "queue" / "rv-x.md"
    assert run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    old = time.time() - 30; os.utime(f, (old, old))
    assert run.take("a") is None and f.exists()
    assert run.take("b")["id"] == "rv-x"
