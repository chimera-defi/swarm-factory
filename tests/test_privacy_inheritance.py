"""Privacy inheritance: a brief derived from a private job stays private, even when the derived header was lost."""
import argparse
import json
import os
import pathlib
import time
import types

import pytest

from conftest import git, lane, mkrepo, point_root
from swarm.core import privacy as P


def _dirs(root):
    for d in ("done", "taken", "queue", "queue-merged", "queue-parked", "queue-rejected"):
        (root / d).mkdir(parents=True, exist_ok=True)


def _source(root, tid, cwd, private=True):
    _dirs(root)
    text = f"cwd: {cwd}\nlane: any\n" + ("privacy: private\n" if private else "") + "Build the source change and run its narrow test.\n"
    (root / "done" / f"{tid}.md").write_text(text)
    return text


def _put(queue, name, cwd, body, age=60):
    f = pathlib.Path(queue) / f"{name}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{body}\n")
    os.utime(f, (time.time() - age,) * 2)
    return f


def test_source_rule_uses_the_owning_repo_of_a_worktree(tmp_path):
    from swarm.core import derived

    root, ws = tmp_path / "state", tmp_path / "workspace"
    _dirs(root)
    privrepo = mkrepo(ws / "privrepo")
    wt = tmp_path / "outside" / "wt"
    wt.parent.mkdir()
    git(privrepo, "worktree", "add", "-q", str(wt), "-b", "wt-branch")
    (root / "done" / "job.md").write_text(f"cwd: {wt}\nlane: any\nBuild the source change and run its narrow test.\n")
    cfg = {"repos": {"workspace": str(ws), "private": ["privrepo"]}}

    assert derived.private_sources(root, "rv-job", "", cfg) == ["job"]
    marked = derived.mark_derived(root, "rv-job", f"cwd: {wt}\nlane: any\nReview the change and report a verdict.\n", cfg)
    assert "privacy: private" in marked[:400]

    (root / "done" / "legacy.md").write_text(f"---\ncwd: {wt}\nlane: any\n---\nRepo {wt}\nBuild the source change.\n")
    assert derived.private_sources(root, "rv-legacy", "", cfg) == ["legacy"]


def test_derived_helper_marks_private_sources_and_leaves_public_sources_public(tmp_path):
    from swarm.core import derived

    root, repo = tmp_path / "state", tmp_path / "repo"
    repo.mkdir()
    _source(root, "job", repo, private=True)
    derived_text = f"cwd: {repo}\nlane: any\nReview the change and report a verdict.\n"
    marked = derived.mark_derived(root, "rv-job", derived_text, {})
    assert marked.startswith(f"cwd: {repo}\nlane: any\nprivacy: private\n")
    assert marked.index("privacy: private") < 400

    (root / "done" / "job.md").write_text(f"cwd: {repo}\nlane: any\nBuild the source change and run its narrow test.\n")
    assert derived.mark_derived(root, "rv-job", derived_text, {}) == derived_text

    (root / "done" / "job-cont.md").write_text(f"cwd: {repo}\nlane: any\nprivacy: private\nFinish the source change.\n")
    assert "privacy: private" in derived.mark_derived(root, "rv-job-cont", derived_text, {})[:400]


@pytest.mark.parametrize("tid,extra", [
    ("rv-job", "Independent review of the source branch."),
    ("rv2-job", "Second independent review of the source branch."),
    ("res-job", "Resolve the rebase conflict of lane/job-swarm onto main."),
    ("rb-repo-job", "rebase on fresh main: resolve conflicts of lane/job-swarm onto main."),
    ("fx-job", "Apply the review fix to the source branch."),
    ("job-cont", "Continue job from its saved worktree."),
    ("job-retry", "Retry the source job on another lane."),
    ("job-rq", "Requeue the source job after it stalled."),
    ("job-again", "Redo the dropped source job."),
    ("job-s1", "Split part one of the source job."),
])
def test_swarm_add_marks_every_derived_id_from_a_private_source(swarm_stack, tmp_path, tid, extra):
    from swarm import cli as swarm_cli

    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=True)
    f = tmp_path / f"{tid}.md"
    f.write_text(f"cwd: {repo}\nlane: free\n{extra} Report the result in the final line.\n")
    sw.cmd_add(argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace=None, priority=None))
    text = (st.root / "queue" / f"{tid}.md").read_text()
    assert "privacy: private" in text[:400], tid


def test_swarm_add_leaves_a_review_of_a_public_source_public(swarm_stack, tmp_path):
    from swarm import cli as swarm_cli

    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=False)
    f = tmp_path / "rv-job.md"
    f.write_text(f"cwd: {repo}\nlane: free\nIndependent review of the source branch. Report the verdict.\n")
    sw.cmd_add(argparse.Namespace(file=str(f), id="rv-job", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace=None, priority=None))
    assert "privacy: private" not in (st.root / "queue" / "rv-job.md").read_text()


def test_queue_review_marks_private_sources_and_leaves_public_sources_public(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    from swarm.core import reviews

    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(reviews, "sensitive_diff", lambda *a, **k: False)
    monkeypatch.setattr(reviews, "review_exists", lambda *a, **k: False)

    _source(st.root, "job", repo, private=True)
    assert reviews.queue_review("job", str(repo), "HEAD", base)
    assert "privacy: private" in (st.root / "queue" / "rv-job.md").read_text()[:400]

    _source(st.root, "public-job", repo, private=False)
    assert reviews.queue_review("public-job", str(repo), "HEAD", base)
    assert "privacy: private" not in (st.root / "queue" / "rv-public-job.md").read_text()


def test_resolver_and_archive_writes_inherit_source_privacy(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    repo = tmp_path / "repo"
    repo.mkdir()
    source = _source(st.root, "job", repo, private=True)

    from swarm.core.landing import resolve, archive
    text = (f"cwd: {repo}\nlane: any\nResolve the rebase conflict of lane/job-swarm onto main.\n"
            "Branch intent (brief job):\nBuild the source change.\n")
    assert resolve._enqueue(st.root, "res-job", text)
    assert "privacy: private" in (st.root / "queue" / "res-job.md").read_text()[:400]

    records = {"job": {"id": "job", "place": "done", "mtime": 1, "text": source}}
    entry = {"tid": "job", "branch": "lane/job-swarm", "category": "test", "how": "test"}
    state, newid = archive.requeue_brief(st.root, entry, records)
    assert (state, newid) == ("requeued", "job-cont")
    assert "privacy: private" in (st.root / "queue" / "job-cont.md").read_text()[:400]


def test_queue_brief_continuation_inherits_source_privacy(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=True)
    monkeypatch.setattr(run, "skip_reason", lambda *a, **k: "")
    monkeypatch.setattr(run.reviews, "skip_reason", lambda *a, **k: "")
    out = st.root / "queue" / "job-cont.md"
    assert run.queue_brief(out, f"cwd: {repo}\nlane: any\nContinue job from its saved worktree and finish it.\n")
    assert "privacy: private" in out.read_text()[:400]


def test_legacy_headerless_review_is_refused_on_prime_and_taken_by_a_private_capable_lane(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({
        "prime": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public"),
        "deepseek": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
    }, repos={"safe": [str(tmp_path / "pubrepo")]})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    monkeypatch.setattr(run, "skip_reason", lambda *a, **k: "")
    monkeypatch.setattr(run.reviews, "skip_reason", lambda *a, **k: "")
    repo = mkrepo(tmp_path / "pubrepo")
    _source(st.root, "job", repo, private=True)
    queued = _put(st.root / "queue", "rv-job", repo, "Independent review of the source branch. Report the verdict.")

    assert run.brief_private("Independent review of the source branch.", {}, "rv-job"), "box privacy uses the same inherited rule"
    assert run.take("prime") is None
    assert queued.exists(), "the legacy review must wait for a private-capable lane, not be dropped or starved"
    task = run.take("deepseek")
    assert task and task["id"] == "rv-job"


def test_scheduler_sees_legacy_source_privacy_and_private_capable_lanes_still_match(swarm_stack, tmp_path):
    st = swarm_stack({
        "prime": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public"),
        "deepseek": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
    }, repos={"safe": [str(tmp_path / "pubrepo")]})
    repo = mkrepo(tmp_path / "pubrepo")
    _source(st.root, "job", repo, private=True)
    _put(st.root / "queue", "rv-job", repo, "Independent review of the source branch. Report the verdict.")

    from swarm.core import scheduler
    cfg = json.loads(st.routing.read_text())
    env = types.SimpleNamespace(ROOT=st.root, sw=types.SimpleNamespace(load=lambda: cfg),
                                routing=types.SimpleNamespace(privacy_scan=P.privacy_scan))
    briefs = scheduler.sweep_queue_briefs(env=env)
    assert briefs and briefs[0]["priv"] is True
    public_lane = cfg["lanes"]["prime"]
    private_lane = cfg["lanes"]["deepseek"]
    assert not scheduler.sweep_lane_match("prime", public_lane, briefs[0], cfg, lambda cwd: True, env=env)
    assert scheduler.sweep_lane_match("deepseek", private_lane, briefs[0], cfg, lambda cwd: True, env=env)


def test_hamster_review_of_a_private_source_is_private_and_not_pinned_to_hamster(tmp_path, monkeypatch):
    from swarm.addons import feedback
    from swarm.core.landing import proof

    root, ws = tmp_path / "state", tmp_path / "workspace"
    repo = ws / "pubrepo"
    repo.mkdir(parents=True)
    _source(root, "job", repo, private=True)
    proof.landed_file(root).write_text("lane/job-swarm\n")
    cfg = {"repos": {"workspace": str(ws), "public": ["pubrepo"], "safe": [], "private": []}}
    monkeypatch.setattr(feedback.config, "load", lambda: cfg)
    sha = "a" * 40

    def fake_git(cwd, *args):
        if args[:1] == ("rev-parse",): return sha + "\n"
        if args[:1] == ("rev-list",): return f"{sha} {'b' * 40}\n"
        if args[:1] == ("diff",): return "diff --git a/x b/x\n+answer\n"
        if args[:1] == ("log",): return "small change\n"
        return ""

    monkeypatch.setattr(feedback, "git", fake_git)
    picks = list(feedback.hamster_reviews(set(), root, "hamster"))
    assert len(picks) == 1
    _key, _stem, text = picks[0]
    assert "privacy: private" in text[:400]
    assert "\nlane: any\n" in text and "\nlane: hamster\n" not in text


def test_oversized_split_parts_and_merge_inherit_source_privacy(swarm_stack, tmp_path):
    from swarm import cli as swarm_cli

    st = swarm_stack({"free": lane(brief_max=500)})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=True)
    body = "Continue the source job. " + "".join(f"detail {i} carries enough context to need its own part. " for i in range(30))
    f = tmp_path / "job-cont.md"
    f.write_text(f"cwd: {repo}\nlane: free\n{body}\n")
    sw.cmd_add(argparse.Namespace(file=str(f), id="job-cont", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace=None, priority=None))
    for name in ("job-cont-p1.md", "job-cont-merge.md"):
        text = (st.root / "queue" / name).read_text()
        assert "privacy: private" in text[:400], name


def test_split_brief_itself_marks_parts_when_called_without_cmd_add(swarm_stack, tmp_path):
    from swarm import cli as swarm_cli

    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=True)
    body = "Continue the source job. " + "with enough carried context to force another part. " * 12
    ids = sw.split_brief(f"cwd: {repo}\nlane: free\n{body}\n", "job-cont", 260, st.root)
    assert ids
    for pid in ids:
        assert "privacy: private" in (st.root / "queue" / f"{pid}.md").read_text()[:400]


def test_batch_brief_inherits_through_members_and_their_branches(swarm_stack, tmp_path):
    from swarm import cli as swarm_cli

    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    _source(st.root, "job", repo, private=True)
    text = (f"cwd: {repo}\nlane: any\nresolve 1 branch conflicts in repo one after another\n"
            "Members: rb-repo-job.\nBranches, in order:\n1. lane/job-swarm onto main\n"
            "Resolve the conflicts, run the tests and report one line per branch.\n")
    f = tmp_path / "rbb-repo-ab12.md"
    f.write_text(text)
    sw.cmd_add(argparse.Namespace(file=str(f), id="rbb-repo-ab12", repo=None, task=None, lane=None, where=None,
                                  run=None, model=None, by=None, replace=None, priority=None))
    assert "privacy: private" in (st.root / "queue" / "rbb-repo-ab12.md").read_text()[:400]
