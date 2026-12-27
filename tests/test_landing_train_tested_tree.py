"""Main only ever moves to a tree a test ran on, whatever the test command or a later branch of the stack does."""
import subprocess
import time

import pytest

from conftest import git
from fixtures_land import land_cfg, train_state
from test_landing_train import _branch, _train


def _green(repo, path, cmd):
    """Does cmd pass on a clean checkout of main?"""
    git(repo, "worktree", "add", "-q", "--detach", str(path), "main")
    return subprocess.run(cmd, shell=True, cwd=path).returncode == 0


def test_a_test_command_that_commits_does_not_get_its_commit_merged(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    before = git(repo, "rev-parse", "main").strip()
    _branch(root, repo, "cc", [("c.txt", "c\n")])
    sly = "echo x > extra.txt && git add extra.txt && git -c user.name=t -c user.email=t@example.com commit -qm extra"
    out = M.run_tick(root=root, cfg=land_cfg(repo, tests=sly), now=time.time())
    assert git(repo, "rev-parse", "main").strip() == before, out
    assert train_state(root, "lane/cc-swarm")["state"] == "test-failed"


def test_a_train_branch_moved_after_its_test_does_not_change_what_is_merged(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "cc", [("c.txt", "c\n")])
    _branch(root, repo, "other", [("other.txt", "never tested\n")])
    (root / "out" / "rv-other.plain.log").unlink()
    land = M.Pass.land

    def moved(self, b):
        git(b.wt, "checkout", "-q", "--detach")
        git(repo, "branch", "-f", b.train, "lane/other-swarm")
        return land(self, b)

    monkeypatch.setattr(M.Pass, "land", moved)
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time(), only_branch="lane/cc-swarm")
    assert "lane/cc-swarm: merged" in out, out
    assert (repo / "c.txt").exists() and not (repo / "other.txt").exists()


@pytest.mark.parametrize("fixed_by_hand", [False, True])
def test_a_stack_whose_fixing_branch_cannot_land_leaves_main_green(swarm_stack, tmp_path, fixed_by_hand):
    """aa is red alone and green with bb on top; bb touches a file with unsaved edits in the main checkout, so it is refused."""
    M, root, repo = _train(swarm_stack, tmp_path, [("a.txt", "bad\n")])
    _branch(root, repo, "aa", [("aa.txt", "aa\n")])
    _branch(root, repo, "bb", [("a.txt", "good\n")])
    (repo / "a.txt").write_text("unsaved\n")
    cmd = "test ! -e aa.txt || " + ("true" if fixed_by_hand else "grep -q good a.txt")
    out = M.run_tick(root=root, cfg=land_cfg(repo, tests=cmd), now=time.time())
    assert _green(repo, tmp_path / "clean", cmd), out
    assert train_state(root, "lane/bb-swarm")["state"] == "dirty-overlap", out
    assert ("lane/aa-swarm: merged" in out) == fixed_by_hand, out
    assert (repo / "a.txt").read_text() == "unsaved\n"
    if not fixed_by_hand: assert train_state(root, "lane/aa-swarm")["state"] == "test-failed", out


def test_a_stack_moves_main_once_and_keeps_a_merge_commit_per_branch(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    for t in ("aa", "bb", "cc"): _branch(root, repo, t, [(t + ".txt", t + "\n")])
    before, moves = git(repo, "rev-parse", "main").strip(), len(git(repo, "reflog", "main").splitlines())
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    subjects = git(repo, "log", "--first-parent", "--format=%s", f"{before}..main").splitlines()
    assert sorted(subjects) == [f"Merge lane/{t}-swarm" for t in ("aa", "bb", "cc")], out
    assert len(git(repo, "reflog", "main").splitlines()) == moves + 1 and not git(repo, "status", "--porcelain", "--untracked-files=no")
