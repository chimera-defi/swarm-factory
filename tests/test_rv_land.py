"""Reviewer-fix branches with a land verdict land their own code commits (lane/rv* backlog rule)."""
import time

import pytest

from conftest import git, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, res_briefs


def _orphan_rv(root, repo, tid, fixfile, verdict="land", parent_merged=True, edit="fix\n"):
    """lane/<tid>-swarm with its work landed on main, then a reviewer branch lane/rv-<tid>-swarm with one fix commit beyond it."""
    make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
    add_worktree(root, repo, tid)
    if parent_merged:
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "-m", f"land {tid}", f"lane/{tid}-swarm")
    git(repo, "checkout", "-q", "-b", f"lane/rv-{tid}-swarm", f"lane/{tid}-swarm")
    (repo / fixfile).write_text(edit)
    git(repo, "add", fixfile)
    git(repo, "commit", "-qm", f"reviewer fix {tid}")
    git(repo, "checkout", "-q", "main")
    ready(root, tid, verdict=verdict)


def test_a_land_verdict_rv_branch_with_fixes_beyond_the_reviewed_branch_lands(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" in out, out
    assert (repo / "fix.txt").read_text() == "fix\n"


@pytest.mark.parametrize("verdict", ["fix", "drop"])
def test_a_fix_or_drop_verdict_rv_branch_never_lands(verdict, swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt", verdict=verdict)
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" not in out, out
    assert not (repo / "fix.txt").exists()


def test_an_rv_branch_whose_reviewed_branch_still_lands_is_not_doubled(swarm_stack, tmp_path):
    """The parent is unmerged: its own landing takes the reviewer fixes onto it."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "aa.txt", parent_merged=False, edit="aa\nfix\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/aa-swarm: merged" in out or res_briefs(root), out
    assert "fix" in (repo / "aa.txt").read_text()


def _candidates(root, repo):
    from swarm.core.landing import ready
    return ready.rv_land_candidates(root, [repo], None)


def test_rv_land_candidates_list_only_land_verdict_orphans(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    rows = _candidates(root, repo)
    assert [r[1] for r in rows] == ["lane/rv-aa-swarm"], rows


def test_rv_land_candidates_never_list_fix_or_drop(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    for verdict, tid in (("fix", "bb"), ("drop", "cc")):
        repo = mkrepo(tmp_path / f"repo-{verdict}")
        _orphan_rv(root, repo, tid, "fix.txt", verdict=verdict)
        assert _candidates(root, repo) == [], verdict


def test_rv_land_candidates_skip_a_branch_whose_reviewed_branch_still_lands(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "aa.txt", parent_merged=False, edit="aa\nfix\n")
    assert _candidates(root, repo) == []


def test_rv_land_candidates_skip_a_fix_already_ported_to_main(swarm_stack, tmp_path):
    """The port resolved differently (other patch), but kept author time and subject."""
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    git(repo, "cherry-pick", "-n", "lane/rv-aa-swarm")
    (repo / "fix.txt").write_text("fix, adapted\n")
    git(repo, "add", "fix.txt")
    git(repo, "commit", "-qC", "lane/rv-aa-swarm")
    assert _candidates(root, repo) == []


def test_each_land_verdict_rv_branch_lands_its_own_fixes(swarm_stack, tmp_path):
    """A sibling reviewer branch's commits are its own: they are not taken onto or allowed to block another."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt", edit="fix1\n")
    git(repo, "checkout", "-q", "-b", "lane/rv2-aa-swarm", "lane/aa-swarm")
    (repo / "fix2.txt").write_text("fix2\n")
    git(repo, "add", "fix2.txt")
    git(repo, "commit", "-qm", "reviewer fix2 aa")
    git(repo, "checkout", "-q", "main")
    (root / "out" / "rv2-aa.lane-rv2-aa-swarm.log").write_text("VERDICT: land\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" in out, out
    assert "lane/rv2-aa-swarm: merged" in out, out
    assert (repo / "fix.txt").read_text() == "fix1\n"
    assert (repo / "fix2.txt").read_text() == "fix2\n"


def test_unlanded_rv_dry_run_includes_a_tested_repo_outside_the_landing_config(swarm_stack, tmp_path, capsys):
    import json
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/other-swarm": {"state": "tested", "repo": str(repo)}}}))
    from swarm import cli
    cli.ROOT = root
    cli.cmd_unlanded_rv(None)
    out = capsys.readouterr().out
    assert "lane/rv-aa-swarm" in out and "count: 1" in out, out
