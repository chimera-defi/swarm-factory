"""A job whose run cleaned the box work dir before read-back: the timeout path must fail loudly, not drop the work as git exit 1."""
import os, pathlib, subprocess, sys, shutil

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest
from swarm.boxes import job


class Box:
    MAX_IN = None

    def put(self, did, path, data):
        pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else pathlib.Path(data).read_bytes())
        return True

    def get(self, did, path): return b""

    def drs(self, did, cmd, timeout=60, env=None):
        if "exit 124" in cmd:   # the run ended; its tests cleaned the box work dir before read-back
            m = __import__("re").search(r"cd (\S+job-rbtest\S*)", cmd)
            if m: shutil.rmtree(m.group(1), ignore_errors=True)
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def test_timeout_job_with_wiped_box_tmp_fails_loudly(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    (repo / "F").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "M1"], check=True)
    wt = tmp_path / "wt"; subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "lane/task-swarm", str(wt), "main"], check=True)
    (wt / "F").write_text("lane\n")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "lane"], check=True)
    with pytest.raises(RuntimeError) as e:
        job.run_job("box", "rbtest", str(wt), "exit 124", "", 60, backend=Box())
    assert "box lost the run's output" in str(e.value), str(e.value)
