"""Box read-back of a job that rewrites a conflicting branch onto main, and its git diagnostic on a real conflict."""
import os, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest
from swarm.boxes import devin, job


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Box:
    MAX_IN = None

    def __init__(self):
        self.CACHE = str(pathlib.Path("/tmp") / f"rb-conflict-cache-{os.getpid()}")

    def put(self, did, path, data):
        pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else pathlib.Path(data).read_bytes())
        return True

    def get(self, did, path): return b""

    def drs(self, did, cmd, timeout=60, env=None):
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def _diverged(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "F").write_text("a\n"); _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "M1")
    wt = tmp_path / "wt"; _git(repo, "worktree", "add", "-q", "-b", "lane/task-swarm", str(wt), "main")
    (wt / "F").write_text("lane\n"); _git(wt, "commit", "-qam", "lane")
    (repo / "F").write_text("fix\n"); _git(repo, "commit", "-qam", "M2")
    return repo, wt


def test_rewrite_onto_main_reads_back_instead_of_failing_git_exit_1(tmp_path):
    repo, wt = _diverged(tmp_path)
    b = "lane/task-swarm"
    cmd = f"git checkout -qB {b} main && printf 'resolved\\n' > F && git add F && git -c user.name=t -c user.email=t@t commit -qm resolved"
    rc, log, patch, files = job.run_job("box", "rb1", str(wt), cmd, "", 60, backend=Box(), branches=["main"])
    assert rc == 0 and b"+resolved" in patch and "could not be read back" not in log, (rc, log, patch)


def test_merge_conflict_keeps_git_diagnostic_in_the_note(tmp_path):
    repo, wt = _diverged(tmp_path)
    # host worktree starts on main (M2); the job switches to the older conflicting lane
    _git(repo, "checkout", "-q", "-b", "host", "main")
    _git(wt, "checkout", "-q", "main")
    cmd = "git checkout -qB old HEAD~1 && printf 'other\\n' > F && git add F && git -c user.name=t -c user.email=t@t commit -qm other"
    with pytest.raises(RuntimeError) as e:
        job.run_job("box", "rb2", str(wt), cmd, "", 60, backend=Box(), branches=["main"])
    assert "CONFLICT" in str(e.value), str(e.value)
