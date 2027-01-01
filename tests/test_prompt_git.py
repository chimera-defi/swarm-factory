# merged from test_prompt_shared_git_822.py
import os
import subprocess

from swarm.core import config, prompt


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)


def _repo(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.py").write_text("base\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "lane/work")
    (repo / "a.py").write_text("base\nmore\n")
    _git(repo, "commit", "-qam", "work")
    _git(repo, "checkout", "-q", "main")
    return repo


def test_branch_notes_runs_git_through_the_shared_config_runner(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    calls = []
    real = config.git_process

    def spy(path, *args, **kw):
        calls.append((str(path), args))
        return real(path, *args, **kw)

    monkeypatch.setattr(config, "git_process", spy)
    out = prompt.branch_notes(f"cwd: {repo}\npaths: a.py\n")
    assert calls, "branch_notes must run git through config.git_process, not its own subprocess helper"
    assert "lane/work" in out, out
