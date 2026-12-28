"""Box branch bring-back keeps committed branch work when a rebase job ends on a lane branch or an exclude is missing."""
import pathlib, subprocess, sys

import pytest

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
