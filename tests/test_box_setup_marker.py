"""ASKS 903: box setup reply without a marker names why, and Agent37 keeps the real exit code and stderr."""
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import agent37, job


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _repo_with_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "lane/job-swarm", str(wt), "main")
    return repo, wt


class NoMarkerBox:
    """Fake backend whose setup drs returns rc=0 with empty output, like a lost/disk-full detached reply."""

    MAX_IN = None
    CACHE_MIN = 0
    BOOTS = {}
    kinds = staticmethod(lambda cmd: [])
    manifest_boot = staticmethod(lambda w: "true")

    def put(self, did, path, data):
        return True

    def get(self, did, path):
        return b""

    def drs(self, did, cmd, timeout=60, env=None):
        return 0, ""


def test_setup_reply_without_marker_names_the_missing_marker_and_empty_output(tmp_path, monkeypatch):
    _, wt = _repo_with_worktree(tmp_path)
    with pytest.raises(RuntimeError) as err:
        job.run_job("box", "bj", str(wt), "echo hi", "", 60, backend=NoMarkerBox())
    msg = str(err.value)
    assert "snapshot setup failed in sandbox" in msg
    assert "no <<<>>> marker in box reply" in msg and "rc=0" in msg and "empty output" in msg


def test_agent37_drs_keeps_real_rc_and_stderr_when_marker_is_missing(monkeypatch):
    monkeypatch.setattr(agent37, "_exec_response",
                        lambda did, cmd, timeout, env=None: {"exit_code": 137, "stdout": "", "stderr": "Killed\n"})
    assert agent37.drs("box", "cmd", 60) == (137, "Killed\n")
