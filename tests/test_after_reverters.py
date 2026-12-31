"""landing.after's persistent reverter cache: exact merge semantics and incremental reads."""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core.landing import after

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=ENV).stdout.strip()


def mkrepo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def test_incremental_reverter_merge_keeps_newest_first_semantics():
    old = {"target": "old-revert", "other": "other-revert"}
    new = {"old-revert": "revert-of-revert", "fresh": "fresh-revert"}
    assert after._merge_reverters(old, new) == {
        "old-revert": "revert-of-revert", "fresh": "fresh-revert", "other": "other-revert"}


def test_reverter_cache_reads_only_new_main_commits_and_nothing_when_main_is_fixed(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path)
    (repo / "x").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "target")
    target = git(repo, "rev-parse", "HEAD")
    git(repo, "revert", "--no-edit", "HEAD")
    first = git(repo, "rev-parse", "main")
    state = tmp_path / "state"
    state.mkdir()
    got = after._reverters(str(repo), state, {})
    assert got == {target: first}

    (repo / "later").write_text("later\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "later")
    second = git(repo, "rev-parse", "main")
    calls, real = [], after._git_log_pairs
    def spy(cwd, rev_range):
        calls.append(rev_range)
        return real(cwd, rev_range)
    monkeypatch.setattr(after, "_git_log_pairs", spy)
    assert after._reverters(str(repo), state, {}) == got
    assert calls == [f"{first}..{second}"]
    calls.clear()
    assert after._reverters(str(repo), state, {}) == got
    assert calls == []
