# merged from test_box_branch_bringback_1228.py
"""Box branch bring-back keeps committed branch work when a rebase job ends on a lane branch or an exclude is missing."""
import pathlib, subprocess, sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "src")):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import job


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Box:
    MAX_IN = None

    def put(self, did, path, data):
        pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else pathlib.Path(data).read_bytes())
        return True

    def get(self, did, path):
        p = pathlib.Path(path)
        return p.read_bytes() if p.exists() else b""

    def drs(self, did, cmd, timeout=60, env=None):
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def _repo_with_worktree(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "shared.txt").write_text("old\n"); (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "base")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "lane/job-swarm", str(wt), "main")
    return repo, wt


def test_a_rebase_job_ending_on_a_dirty_lane_branch_returns_its_branch(tmp_path):
    repo, wt = _repo_with_worktree(tmp_path)
    _git(repo, "checkout", "-q", "-b", "lane/a", "main")
    (repo / "a.txt").write_text("lane work\n"); _git(repo, "add", "-A"); _git(repo, "commit", "-qm", "lane work")
    _git(repo, "checkout", "-q", "main")
    (repo / "shared.txt").write_text("new main\n"); _git(repo, "commit", "-qam", "main moved")
    cmd = "git checkout -q lane/a && git rebase main && echo dirty >> shared.txt"
    got = {}
    rc, log, patch, files = job.run_job("box", "bj", str(wt), cmd, "", 60, backend=Box(),
                                        branches=["main", "lane/a"], lane_refs=got)
    kept, lost, moves = job.park_refs(str(repo), "bj", got)
    assert rc == 0 and not got.get("error") and not lost, (log, got, lost)
    assert any(x.startswith("lane/a@") for x in kept), kept
    assert "dirty" in _git(repo, "show", job._parked("bj", "lane/a") + ":shared.txt")


def test_an_exclude_missing_in_the_box_does_not_drop_moved_branches(tmp_path, monkeypatch):
    for k in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"): monkeypatch.setenv(k, "2026-01-01T00:00:00Z")   # host and box make the same base commit across a second tick
    host = tmp_path / "host"; host.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(host)], check=True)
    (host / "f").write_text("a\n"); _git(host, "add", "f"); _git(host, "commit", "-qm", "a")
    base = _git(host, "rev-parse", "HEAD")
    tree = _git(host, "rev-parse", "HEAD^{tree}")
    orphan = subprocess.run(["git", "-C", str(host), "-c", "user.name=t", "-c", "user.email=t@t",
                             "commit-tree", tree, "-m", "only on host"], capture_output=True, text=True, check=True).stdout.strip()
    boxrepo = tmp_path / "box"; boxrepo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(boxrepo)], check=True)
    (boxrepo / "f").write_text("a\n"); _git(boxrepo, "add", "f"); _git(boxrepo, "commit", "-qm", "a")
    assert _git(boxrepo, "rev-parse", "HEAD") == base
    _git(boxrepo, "checkout", "-q", "-b", "lane/x", "main")
    (boxrepo / "x").write_text("x\n"); _git(boxrepo, "add", "-A"); _git(boxrepo, "commit", "-qm", "x")
    tip = _git(boxrepo, "rev-parse", "HEAD")
    _git(boxrepo, "branch", "lane/job-swarm", "main")
    after = {"refs/heads/lane/x": tip, "refs/heads/lane/job-swarm": base}
    before = {"refs/heads/main": orphan, "refs/heads/lane/x": base, "refs/heads/lane/job-swarm": base}
    got = {}
    job._bring_refs(Box(), "box", str(boxrepo), "bj", str(host), "lane/job-swarm", orphan, before, got, True,
                    heads=("refs/heads/lane/x", after, tip))
    kept, lost, moves = job.park_refs(str(host), "bj", got)
    assert any(x.startswith(f"lane/x@{tip[:12]}") for x in kept) and not lost, (got, kept, lost)
    assert _git(host, "rev-parse", "refs/swarm-box/bj/lane/x") == tip

# merged from test_box_readback_conflict_1228.py
"""Box read-back of a job that rewrites a conflicting branch onto main, and its git diagnostic on a real conflict."""
import os, pathlib as _boxreadbackconflict1_pathlib, subprocess as _boxreadbackconflict1_subprocess, sys as _boxreadbackconflict1_sys

_boxreadbackconflict1_ROOT = _boxreadbackconflict1_pathlib.Path(__file__).resolve().parents[1]
for p in (str(_boxreadbackconflict1_ROOT), str(_boxreadbackconflict1_ROOT / "src")):
    if p not in _boxreadbackconflict1_sys.path:
        _boxreadbackconflict1_sys.path.insert(0, p)

import pytest
from swarm.boxes import devin, job as _boxreadbackconflict1_job


def _boxreadbackconflict1_git(repo, *args):
    return _boxreadbackconflict1_subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class _boxreadbackconflict1_Box:
    MAX_IN = None

    def __init__(self):
        self.CACHE = str(_boxreadbackconflict1_pathlib.Path("/tmp") / f"rb-conflict-cache-{os.getpid()}")

    def put(self, did, path, data):
        _boxreadbackconflict1_pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else _boxreadbackconflict1_pathlib.Path(data).read_bytes())
        return True

    def get(self, did, path): return b""

    def drs(self, did, cmd, timeout=60, env=None):
        r = _boxreadbackconflict1_subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def _diverged(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    _boxreadbackconflict1_git(repo, "init", "-q", "-b", "main")
    (repo / "F").write_text("a\n"); _boxreadbackconflict1_git(repo, "add", "-A"); _boxreadbackconflict1_git(repo, "commit", "-qm", "M1")
    wt = tmp_path / "wt"; _boxreadbackconflict1_git(repo, "worktree", "add", "-q", "-b", "lane/task-swarm", str(wt), "main")
    (wt / "F").write_text("lane\n"); _boxreadbackconflict1_git(wt, "commit", "-qam", "lane")
    (repo / "F").write_text("fix\n"); _boxreadbackconflict1_git(repo, "commit", "-qam", "M2")
    return repo, wt


def test_rewrite_onto_main_reads_back_instead_of_failing_git_exit_1(tmp_path):
    repo, wt = _diverged(tmp_path)
    b = "lane/task-swarm"
    cmd = f"git checkout -qB {b} main && printf 'resolved\\n' > F && git add F && git -c user.name=t -c user.email=t@t commit -qm resolved"
    rc, log, patch, files = _boxreadbackconflict1_job.run_job("box", "rb1", str(wt), cmd, "", 60, backend=_boxreadbackconflict1_Box(), branches=["main"])
    assert rc == 0 and b"+resolved" in patch and "could not be read back" not in log, (rc, log, patch)


def test_merge_conflict_keeps_git_diagnostic_in_the_note(tmp_path):
    repo, wt = _diverged(tmp_path)
    # host worktree starts on main (M2); the job switches to the older conflicting lane
    _boxreadbackconflict1_git(repo, "checkout", "-q", "-b", "host", "main")
    _boxreadbackconflict1_git(wt, "checkout", "-q", "main")
    cmd = "git checkout -qB old HEAD~1 && printf 'other\\n' > F && git add F && git -c user.name=t -c user.email=t@t commit -qm other"
    with pytest.raises(RuntimeError) as e:
        _boxreadbackconflict1_job.run_job("box", "rb2", str(wt), cmd, "", 60, backend=_boxreadbackconflict1_Box(), branches=["main"])
    assert "CONFLICT" in str(e.value), str(e.value)

# merged from test_box_readback_losttmp_1230.py
"""A job whose run cleaned the box work dir before read-back: the timeout path must fail loudly, not drop the work as git exit 1."""
import os as _boxreadbacklosttmp12_os, pathlib as _boxreadbacklosttmp12_pathlib, subprocess as _boxreadbacklosttmp12_subprocess, sys as _boxreadbacklosttmp12_sys, shutil

_boxreadbacklosttmp12_ROOT = _boxreadbacklosttmp12_pathlib.Path(__file__).resolve().parents[1]
for p in (str(_boxreadbacklosttmp12_ROOT), str(_boxreadbacklosttmp12_ROOT / "src")):
    if p not in _boxreadbacklosttmp12_sys.path:
        _boxreadbacklosttmp12_sys.path.insert(0, p)

import pytest as _boxreadbacklosttmp12_pytest
from swarm.boxes import job as _boxreadbacklosttmp12_job


class _boxreadbacklosttmp12_Box:
    MAX_IN = None

    def put(self, did, path, data):
        _boxreadbacklosttmp12_pathlib.Path(path).write_bytes(data if isinstance(data, bytes) else _boxreadbacklosttmp12_pathlib.Path(data).read_bytes())
        return True

    def get(self, did, path): return b""

    def drs(self, did, cmd, timeout=60, env=None):
        if "exit 124" in cmd:   # the run ended; its tests cleaned the box work dir before read-back
            m = __import__("re").search(r"cd (\S+job-rbtest\S*)", cmd)
            if m: shutil.rmtree(m.group(1), ignore_errors=True)
        r = _boxreadbacklosttmp12_subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in r.stdout else r.stdout


def test_timeout_job_with_wiped_box_tmp_fails_loudly(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    (repo / "F").write_text("a\n")
    _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "M1"], check=True)
    wt = tmp_path / "wt"; _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "lane/task-swarm", str(wt), "main"], check=True)
    (wt / "F").write_text("lane\n")
    _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    _boxreadbacklosttmp12_subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "lane"], check=True)
    with _boxreadbacklosttmp12_pytest.raises(RuntimeError) as e:
        _boxreadbacklosttmp12_job.run_job("box", "rbtest", str(wt), "exit 124", "", 60, backend=_boxreadbacklosttmp12_Box())
    assert "box lost the run's output" in str(e.value), str(e.value)
