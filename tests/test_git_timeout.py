# merged from test_git_timeout_696.py
"""A stuck git call in worker or hamster is cut off by a timeout instead of blocking the caller."""
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from swarm.boxes import hamster
from swarm.core import worker


def hanging_git(tmp_path, monkeypatch, seconds=2):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "git"
    script.write_text(f"#!/bin/sh\nexec sleep {seconds}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))


def test_worker_git_times_out_and_keeps_none_on_failure(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    assert worker.git(tmp_path, "status") is None
    assert time.monotonic() - t0 < 1.5


def test_slow_worktree_add_finishes_past_normal_git_timeout(tmp_path, monkeypatch):
    repo, tree = tmp_path / "repo", tmp_path / "tree"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    (repo / ".gitattributes").write_text("data filter=slow\n")
    (repo / "data").write_text("payload\n")
    git("add", ".gitattributes", "data")
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    git("config", "filter.slow.smudge", "sleep 0.4 && cat")
    monkeypatch.setattr(worker, "GIT_TIMEOUT", 0.2)
    result = worker.git(repo, "worktree", "add", str(tree), "-b", "lane/slow-swarm")
    assert not (repo / ".git/worktrees/tree/locked").exists()
    assert result is not None
    assert (tree / "data").read_text() == "payload\n"


def test_hamster_git_times_out_and_keeps_empty_on_failure(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(hamster, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    assert hamster.git(tmp_path, "status") == ""
    assert time.monotonic() - t0 < 1.5


def test_hamster_internal_git_times_out_with_nonzero_result(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(hamster, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    r = hamster._git(tmp_path, "status")
    assert r.returncode != 0 and isinstance(r.stdout, str)
    assert time.monotonic() - t0 < 1.5
