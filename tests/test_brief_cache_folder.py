"""A brief's `cache: PATH` links (or copies) an ignored folder into its worktree; an escaping path is refused.

Hermetic: temp repo, temp swarm root; no live state. Run: python3 -m pytest tests/test_brief_cache_folder.py -q
"""
import pathlib
import subprocess

import pytest

from conftest import lane


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / ".gitignore").write_text(".cache/\n")
    (path / "a.txt").write_text("base\n")
    (path / ".cache").mkdir()
    (path / ".cache" / "marker").write_text("cached\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "base")
    return path


def test_cache_folder_reaches_the_worktree(swarm_stack, tmp_path):
    run = swarm_stack({"any": lane(cap=1)}).load("run")
    repo = _repo(tmp_path / "repo")
    task = {"id": "cache-job", "cwd": str(repo), "brief": "Do the work.\n", "opts": {"cache": ".cache"}}

    cwd, tree = run.worktree(task)

    assert tree, "a git repo brief gets a worktree"
    assert (pathlib.Path(tree[1]) / ".cache" / "marker").read_text() == "cached\n"
    assert _git(tree[1], "status", "--porcelain") == "", "the seeded cache stays ignored, not an untracked symlink"


@pytest.mark.parametrize("cache", ["../outside", str(pathlib.Path("/tmp") / "outside")])
def test_cache_outside_the_repo_is_refused(swarm_stack, tmp_path, cache):
    run = swarm_stack({"any": lane(cap=1)}).load("run")
    repo = _repo(tmp_path / "repo")
    task = {"id": "cache-job", "cwd": str(repo), "brief": "Do the work.\n", "opts": {"cache": cache}}

    with pytest.raises(RuntimeError, match="outside the repo"):
        run.worktree(task)


@pytest.mark.parametrize("cache", ["../outside", "/tmp/outside"])
def test_add_rejects_a_cache_path_outside_the_repo(tmp_path, cache):
    from swarm.core import brief

    repo = _repo(tmp_path / "repo")
    text = f"cwd: {repo}\nlane: any\ncache: {cache}\nDo the work and run its test.\n"
    errs = brief.problems(text)
    assert any("cache" in e and "inside the repo" in e for e in errs), errs


def test_frontmatter_brief_keeps_cache_header():
    from swarm.core import claim

    text = "---\ncwd: /tmp/repo\nlane: any\ncache: .cache\n---\nDo the work\n"
    assert "cache: .cache\n" in claim.normalize_text(text)
