"""The config's `review` block: two reviews that must both say land, and a reviewer on another model than the build."""
import json, os, subprocess, time

import pytest

import swarm.core.config as config
from conftest import git, lane, mkrepo, point_root
from swarm.core import settings
from swarm.core.landing import ready as land_ready
from test_reviewed_commit import repo   # noqa: F401  (fixture: a reviewed branch and its verdict logs)


def _rule(monkeypatch, two=False, other=False):
    monkeypatch.setattr(config, "review_rule", lambda: (two, other))


def test_with_two_reviews_both_must_say_land(repo, monkeypatch):   # noqa: F811
    tip = repo.g("rev-parse", "lane/a-1-swarm")
    assert repo.ready() == ("READY", ""), "one review is the default"
    _rule(monkeypatch, two=True)
    assert repo.ready() == ("READY", ""), "reviewed before the setting was on: nothing to wait for"
    tip = repo.commit("g", "a fix\n"); repo.review("rv-a-1-rq", tip)
    assert repo.ready() == ("READY", ""), "no second review was ever asked for, so the change waits for none"
    (repo.root / "queue" / "rv2-a-1.md").write_text("cwd: /x\nlane: any\nReview.\n")
    assert repo.ready() == ("", "waits for its second review")
    repo.review("rv2-a-1", tip, "drop - loses data"); assert repo.ready() == ("", "a reviewer said drop")
    repo.review("rv2-a-1", tip); assert repo.ready() == ("READY", "")
    late = repo.commit("h", "a fix\n"); assert repo.ready()[0] == "", "a changed branch is reviewed again"
    repo.review("rv-a-1-rq", late)
    assert repo.ready() == ("", "waits for its second review"), "both fresh approvals are needed after a change"
    repo.review("rv2-a-1-rq", late); assert repo.ready() == ("READY", ""), "both fresh reviews cover the change"


def test_the_list_and_the_train_apply_the_same_two_review_rule(repo, monkeypatch):   # noqa: F811
    """The train asks policy_block when a resolved branch comes back; it must refuse what the list refuses."""
    br = "lane/a-1-swarm"
    def train_says():
        verdicts, _ = land_ready.standing(str(repo.path), "main", br, "a-1", repo.root)
        assert "land" in verdicts
        return land_ready.policy_block(str(repo.path), "main", br, "a-1", verdicts, repo.root)
    tip = repo.g("rev-parse", br)
    _rule(monkeypatch, two=True)
    monkeypatch.setitem(settings.SETTINGS, "landing.verdict_words", (["ship-ok"], ""))
    repo.review("rv2-a-1", tip, "not ship-ok")
    assert repo.ready()[1] == train_says() == "a reviewer said drop", "an answer without land never lands"
    repo.review("rv2-a-1", tip); assert repo.ready() == ("READY", "") and train_says() == ""
    late = repo.commit("h", "a fix\n"); repo.review("rv-a-1-rq", late)
    assert repo.ready()[1] == train_says() == "waits for its second review", "the second review read the old content"
    repo.review("rv2-a-1-rq", late); assert repo.ready() == ("READY", "") and train_says() == ""
    monkeypatch.setattr(land_ready, "_lockfile_only", lambda *a: True)
    assert repo.ready()[1] == train_says() == land_ready.LOCKFILE_ONLY, "a changed branch with both reviews still meets the later checks"


@pytest.fixture
def runner(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="p/one"), "b": lane(model="p/two"), "c": lane(model="p/two")})
    from swarm.app import runner as _runner
    run = _runner()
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
    assert run.same_model("rv3-x", "a") and not run.same_model("rv3-x", "b"), "rv3+ reviews follow the same other-model rule"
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


def test_a_leak_export_or_money_diff_gets_one_adversarial_review(runner, monkeypatch):
    run, root, r = runner
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", (["privacy_scan"], ""))
    assert run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == ["rv-x.md"], "ordinary diff: one review"
    for p in (root / "queue").glob("*.md"): p.unlink()
    (r / "n.py").write_text("def privacy_scan(t):\n    return t\n")
    git(r, "add", "n.py"); git(r, "commit", "-qm", "touch a leak check")
    assert run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    assert sorted(p.name for p in (root / "queue").glob("*.md")) == ["rv-x.md", "rv2-x.md"], "sensitive diff gets the second, adversarial review"
    assert "what input does the new check now let through that the old one stopped?" in (root / "queue" / "rv2-x.md").read_text().lower()
    assert "let through that the old one stopped" not in (root / "queue" / "rv-x.md").read_text()
    assert not run.queue_branch_review("x", str(r), "lane/x-swarm", str(r)), "only one adversarial review"
    (root / "out" / "rv-x.a.log").write_text("VERDICT: land\n")
    body = (root / "queue" / "rv2-x.md").read_text()
    assert run.skip_reason("rv2-x", str(r), body) is None, "the adversarial review still runs after the first says land"
    assert not run.queue_branch_review("x", str(r), "lane/x-swarm", str(r)), "an existing adversarial brief is not queued twice"
    git(r, "checkout", "-q", "-b", "lane/y-swarm")
    (r / "scripts").mkdir(); (r / "scripts/export.sh").write_text("#!/bin/bash\n")
    git(r, "add", "scripts/export.sh"); git(r, "commit", "-qm", "touch export")
    assert run.queue_branch_review("y", str(r), "lane/y-swarm", str(r))
    assert "Adversarial review" in (root / "queue" / "rv2-y.md").read_text(), "a check path triggers too"


def test_a_stale_first_review_is_due_again_when_only_the_second_covers_head(runner, monkeypatch):
    run, root, r = runner
    _rule(monkeypatch, two=True)
    assert run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    old = git(r, "rev-parse", "HEAD").strip()
    (r / "p.py").write_text("p = 2\n")
    git(r, "add", "p.py")
    git(r, "commit", "-qm", "second")
    head = git(r, "rev-parse", "HEAD").strip()
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "rv-x.md").write_text(f"cwd: {r}\nlane: any\ncommit: {old}\nReview.\n")
    (root / "done" / "rv2-x.md").write_text(f"cwd: {r}\nlane: any\ncommit: {head}\nSecond review.\n")
    (root / "out").mkdir(exist_ok=True)
    (root / "out" / "rv-x.a.log").write_text("VERDICT: land\n")
    (root / "out" / "rv2-x.a.log").write_text("VERDICT: land\n")
    body = f"Independent review of commits abc..{head} in this repo.\ncommit: {old}\n"
    assert run.skip_reason("rv-x", str(r), body) is None, "the stale first review is due again"
    fresh = f"Independent review of commits abc..{head} in this repo.\ncommit: {head}\n"
    assert run.skip_reason("rv2-x", str(r), fresh) == "review verdict already exists", "the fresh second review is not due again"
