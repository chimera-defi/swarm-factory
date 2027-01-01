# merged from test_worktree_unborn_1231.py
"""A repo with no commits yet (unborn HEAD) still gets its lane worktree and branch, on first run and on retry.

Run: uv run --frozen python -m pytest tests/test_worktree_unborn_1231.py -q
"""
from conftest import git, lane
from swarm.core import worktree

LANES = {
    "any": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any"),
}


def _empty_repo(path):
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "t")
    git(path, "config", "user.email", "t@t")
    return path


def test_worktree_creates_a_branch_in_a_repo_with_no_commits(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    run = stack.load("run")
    repo = _empty_repo(tmp_path / "repo")
    task = {"id": "empty", "cwd": str(repo), "brief": "x\n", "opts": {}}
    _cwd, tree = run.worktree(task)
    assert tree is not None and tree[2] == "lane/empty-swarm"
    assert git(tree[1], "symbolic-ref", "--short", "HEAD").strip() == "lane/empty-swarm"


def test_worktree_reuses_an_existing_unborn_branch_worktree(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = _empty_repo(tmp_path / "repo")
    wt = root / "work" / "retry"
    git(repo, "worktree", "add", "-q", "-b", "lane/retry-swarm", str(wt))
    task = {"id": "retry", "cwd": str(repo), "brief": "x\n", "opts": {}}
    _cwd, tree = run.worktree(task)
    assert tree is not None and tree[2] == "lane/retry-swarm"
    assert git(wt, "symbolic-ref", "--short", "HEAD").strip() == "lane/retry-swarm"
