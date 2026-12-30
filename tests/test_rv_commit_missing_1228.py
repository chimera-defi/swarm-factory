"""A review whose commit lives in the repo behind its worktree (or on a box branch), not in the worktree itself, must be accepted."""
import os, time

import pytest

from conftest import git, lane, mkrepo



def _repo_with_change(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text("changed\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def test_a_review_reads_its_commit_from_the_repo_behind_an_otherwise_empty_worktree(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "work"
    wt.mkdir()
    body = f"Independent review of commits {base[:10]}..HEAD in this repo."
    opts = {"repo": str(repo), "commit": head[:10]}
    cwd, text = run.rv_retarget("rv-x", str(wt), body, opts)
    assert cwd == str(repo), cwd
    assert opts["at"] == head
    assert f"commits {base[:10]}..{head}" in text
    assert "+changed" in run.subq_diff(cwd, text)


def test_a_review_whose_header_repo_points_at_a_worktree_finds_the_parent_repo(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/other-swarm", str(wt), "main")
    # the worktree is real and shares the repo; make the commit reachable only from the parent repo
    git(repo, "update-ref", "refs/swarm-box/box-1/lane/x", head)
    body = f"Independent review of commits {base[:10]}..HEAD in this repo."
    opts = {"repo": str(wt), "commit": head[:10]}
    cwd, text = run.rv_retarget("rv-y", str(wt / "gone"), body, opts)
    assert cwd == os.path.realpath(str(repo)), cwd
    assert opts["at"] == head and f"{base[:10]}..{head}" in text


def test_a_review_endpoint_living_in_the_repo_behind_the_worktree_is_not_rejected(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/other-swarm", str(wt), "main")
    brief = f"Independent review of commits {base[:10]}..{head} in this repo."
    branches = run.box_branches(brief, str(wt), strict=True)
    assert "main" in branches and head in branches and base[:10] in branches, branches


def test_a_review_queued_for_a_commit_in_the_parent_repo_is_taken(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    run = st.load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "work"
    wt.mkdir()
    f = st.root / "queue" / "rv-taken.md"
    f.write_text(f"cwd: {wt}\nlane: any\nrepo: {repo}\ncommit: {head[:10]}\n"
                 f"Independent review of commits {base[:10]}..HEAD in this repo.\n")
    os.utime(f, (time.time() - 300, time.time() - 300))
    task = run.take("free")
    assert task and task["id"] == "rv-taken", task
    assert task["cwd"] == str(repo) and task["opts"]["at"] == head, task



def test_a_review_whose_landhost_worktree_is_gone_reads_commit_from_job_brief_repo(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    run = st.load("run")
    repo, base, head = _repo_with_change(tmp_path)
    landhost = "landhost-chimericlabs-llc-202612300149"
    gone = st.root / "work" / landhost
    (st.root / "done").mkdir(exist_ok=True)
    (st.root / "done" / f"{landhost}.md").write_text(f"cwd: {repo}\nlane: commandcode\nrepo: {repo}\nLand it.\n")
    f = st.root / "queue" / "rv-landhosted.md"
    f.write_text(f"cwd: {gone}\nlane: any\nrepo: {gone}\ncommit: {head[:10]}\n"
                 f"Independent review of commits {base[:10]}..HEAD in this repo.\n")
    os.utime(f, (time.time() - 300, time.time() - 300))
    task = run.take("free")
    assert task and task["id"] == "rv-landhosted", task
    assert task["cwd"] == os.path.realpath(str(repo)), task["cwd"]
    assert task["opts"]["at"] == head

def test_a_review_whose_checkout_lacked_its_branch_records_no_verdict_and_needs_it_to_start(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    git(repo, "branch", "lane/target-1-swarm", head)
    missing = ("The lane branch lane/target-1-swarm is missing from this worktree\n"
               "VERDICT: drop - branch lane/target-1-swarm is missing from this worktree\n")
    assert run.land_ready.review_outcome(missing)[0] is None, "an absent-branch drop is no verdict"
    assert run.land_ready.absent_drop(missing)
    assert run.land_ready.review_outcome("VERDICT: drop - branch is missing tests for the parser\n")[0] == "drop"
    assert run.review_target_present("rv-target-1", str(repo), "review lane/target-1-swarm", {})
    assert not run.review_target_present("rv-gone-1", str(repo), "review lane/gone-1-swarm", {})
    cwd, _ = run.rv_retarget("rv-target-1", str(repo), "review lane/target-1-swarm (git diff main...lane/target-1-swarm)", {})
    assert cwd == str(repo)
    with pytest.raises(AssertionError, match="review branch"):
        run.rv_retarget("rv-gone-1", str(repo), "review lane/gone-1-swarm (git diff main...lane/gone-1-swarm)", {})
    assert "lane/target-1-swarm" in run.box_branches(
        "review lane/target-1-swarm (git diff main...lane/target-1-swarm)", str(repo), strict=True)
    with pytest.raises(RuntimeError, match="review branch"):
        run.box_branches("review lane/gone-1-swarm (git diff main...lane/gone-1-swarm)", str(repo), strict=True)
