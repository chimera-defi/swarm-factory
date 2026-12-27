"""A resolution made inside a merge commit survives the resolver brief, its bundling and the trip through a box."""
import os, pathlib, shutil, subprocess

import pytest

from swarm.core.landing import train as merge_train
from swarm.boxes import job as sandbox
from swarm.core import groom


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"; r.mkdir()
    g = lambda *a, at=r: subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "start")
    return r, g


def test_a_branch_with_merges_is_merged_not_rebased(repo, tmp_path):
    r, g = repo
    for br, name in (("lane/plain-swarm", "a"), ("lane/joined-swarm", "b")):
        g("checkout", "-q", "-b", br, "main"); (r / name).write_text("x\n"); g("add", name); g("commit", "-qm", name)
    g("merge", "-q", "--no-ff", "-m", "join", "lane/plain-swarm"); g("checkout", "-q", "main")
    plain, joined = (merge_train._rebase_fresh_brief(str(r), f"lane/{n}-swarm", "main", "tip moved") for n in ("plain", "joined"))
    assert "rebase lane/plain-swarm onto main" in plain and "git merge --no-ff main" in joined and "rebase lane/" not in joined
    assert "git apply --3way" in merge_train._how(str(r), "lane/joined-swarm", "main", "main")
    for how, want in ((joined, "join"), (merge_train._how(str(r), "lane/joined-swarm", "main", g("rev-parse", "main")), None)):   # the command runs as written
        g("checkout", "-q", "-B", "lane/own-swarm", "main"); cmd = next(l for l in how.splitlines() if l.startswith("    "))
        p = subprocess.run(["bash", "-c", cmd], cwd=r, capture_output=True, text=True, env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
        assert p.returncode == 0 and (r / "a").exists() and (r / "b").exists(), p.stderr
        g("reset", "-q", "--hard")
    g("checkout", "-q", "main")
    stock = lambda t: all(groom.RB_STOCK.fullmatch(l) for l in groom._cbrief.parse_headers(t)[1].splitlines() if l.strip())
    assert stock(plain) and not stock(joined), "the rbb bundle says rebase, so it takes only the stock rebase brief"


def test_a_hand_edit_inside_a_merge_comes_back_from_a_box(repo, tmp_path):
    r, g = repo
    class Box:
        MAX_IN = None
        BOOTS = {"kit": "echo made > made.txt"}   # setup leaves a file behind, so the job's commits sit on a setup commit
        kinds = staticmethod(lambda cmd: ["kit"])
        manifest_boot = staticmethod(lambda w: "true")
        def put(self, did, path, data): pathlib.Path(path).write_bytes(pathlib.Path(data).read_bytes()); return True
        def get(self, did, path): return pathlib.Path(path).read_bytes()
        def drs(self, did, cmd, timeout=60, env=None):
            p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
            return p.returncode, p.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in p.stdout else p.stdout
    wt = tmp_path / "wt"; g("worktree", "add", "-q", "-b", "lane/mj-swarm", str(wt), "main")
    c = "git -c user.name=t -c user.email=t@t"
    cmd = (f"git checkout -qb side && echo s > s && git add s && {c} commit -qm s && git checkout -q lane/mj-swarm && echo o > o && git add o && {c} commit -qm o && "
           f"git merge -q --no-ff --no-commit side && echo hand > s && git add s && {c} commit -qm join")
    got = {}
    rc, log, patch, files = sandbox.run_job("box", "mj", str(wt), cmd, "", 60, backend=Box(), branches=["main"], lane_refs=got)
    sandbox.park_refs(str(r), "mj", got)
    assert rc == 0 and b"+hand" in patch and b"made.txt" not in patch
    assert not sandbox.adopt_own(str(wt), "mj", got), "the branch still holds the setup commit: the patch carries the work"


def test_resolver_briefs_queue_at_review_priority(repo, tmp_path):
    r, g = repo
    root = tmp_path / "root"; root.mkdir()
    merge_train._queue_resolve(root, str(r), "tid", "lane/x-swarm", "res-x", ["f"], "hunks", "task", "intent", 1, False)
    merge_train._queue_rv_resolve(root, str(r), "tid", "lane/x-swarm", "lane/x-swarm", "res-rvx", "why", [("lane/rv-x-swarm", "s")], "task", 1, False)
    brief = merge_train._rebase_fresh_brief(str(r), "lane/x-swarm", "main", "tip moved")
    for stem in ("res-x", "res-rvx"):
        head = (root / "queue" / f"{stem}.md").read_text().splitlines()[:4]
        assert "pri: 7" in head, head
    assert "pri: 7" in brief.splitlines()[:4]


def test_a_branch_that_main_has_moved_past_still_sets_up_in_a_box(repo, tmp_path):
    r, g = repo
    class Box:
        MAX_IN = None
        BOOTS = {}
        kinds = staticmethod(lambda cmd: [])
        manifest_boot = staticmethod(lambda w: "true")
        def put(self, did, path, data): pathlib.Path(path).write_bytes(pathlib.Path(data).read_bytes()); return True
        def get(self, did, path): return pathlib.Path(path).read_bytes()
        def drs(self, did, cmd, timeout=60, env=None):
            p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
            return p.returncode, p.stdout.split("<<<")[-1].split(">>>")[0] if "<<<" in p.stdout else p.stdout
    wt = tmp_path / "wt"; g("worktree", "add", "-q", "-b", "lane/old-swarm", str(wt), "main")
    (wt / "own").write_text("own\n"); g("add", "own", at=wt); g("commit", "-qm", "own", at=wt)
    (r / "newer").write_text("main\n"); g("add", "newer"); g("commit", "-qm", "main moved on")
    rc, log, patch, files = sandbox.run_job("box", "old", str(wt), "cat own; test ! -e newer", "", 60, backend=Box(), branches=["lane/old-swarm"], lane_refs={})
    assert rc == 0 and "own" in log, "the box did not start on the branch's own tip"
