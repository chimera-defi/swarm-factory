# merged from test_feature_closeouts_1229.py
"""Focused coverage for the behavior rows FEATURES_WALK_1228.md marked "no test"."""
import argparse
import subprocess
import time

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state


def _ns(f, tid):
    return argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                              run=None, model=None, by=None, replace=None, priority=None)


def _brief(repo, body, extra=""):
    return f"cwd: {repo}\nlane: free\n{extra}{body}"


def test_add_refuses_a_duplicate_id_wherever_the_live_holder_is(swarm_stack, tmp_path):
    """Duplicate refusal: an id held in queue, taken, done or queue-merged cannot be queued again."""
    st = swarm_stack({"free": lane()})
    from swarm import cli as sw
    sw.ROOT = st.root
    repo1, repo2 = mkrepo(tmp_path / "repo1"), mkrepo(tmp_path / "repo2")
    for place in ("queue", "taken", "done", "queue-merged"):
        (st.root / place).mkdir(exist_ok=True)
        tid = "dup" + place.replace("queue-", "").replace("-", "")
        original = _brief(repo1, "The first task; run the narrow test.\n", "by: alice\n")
        (st.root / place / f"{tid}.md").write_text(original)
        incoming = tmp_path / f"{tid}.md"
        incoming.write_text(_brief(repo2, "A different task; run the narrow test.\n", "by: bob\n"))
        with pytest.raises(SystemExit) as e:
            sw.cmd_add(_ns(incoming, tid))
        msg = str(e.value)
        assert f"duplicate: id {tid} is already held in {place}" in msg
        assert "alice" in msg and str(repo1) in msg
        assert (st.root / place / f"{tid}.md").read_text() == original


def test_a_briefs_branch_and_worktree_names_are_the_job_branch_and_worktree(swarm_stack, tmp_path):
    """Branch/worktree choice: the brief's names are used instead of the default lane/<id>-swarm and work/<id>."""
    stack = swarm_stack({"plain": lane()})
    root, run = stack.root, stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "pick", "cwd": str(repo), "brief": "Build the change.\n",
            "opts": {"worktree": "chosen-place", "branch": "feature/chosen-branch"}}

    cwd, tree = run.worktree(task)

    assert tree[1] == root / "work" / "chosen-place"
    assert tree[2] == "feature/chosen-branch"
    assert cwd == str(root / "work" / "chosen-place")
    assert git(tree[1], "branch", "--show-current").strip() == "feature/chosen-branch"


def _ok_job(root, repo, tid, extra=""):
    (root / "done" / f"{tid}.md").write_text(f"cwd: {repo}\n{extra}Do the work.\n")
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write(f"00:00Z\tplain\t{tid}\tok\tdone\n")


def test_review_none_merges_a_finished_branch_without_a_review_verdict(swarm_stack, tmp_path):
    """Skip review: `review: none` approves the branch itself; no rv log or verdict is needed."""
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    root = point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    _ok_job(root, repo, "nr", extra="review: none\n")
    make_branch(repo, "nr", [("nr.txt", "no review\n")])
    add_worktree(root, repo, "nr")

    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())

    assert "merged" in out, out
    assert (repo / "nr.txt").read_text() == "no review\n"
    assert train_state(root, "lane/nr-swarm")["state"] == "merged"
    assert not list((root / "out").glob("rv-nr.*.log"))


def test_a_local_auto_folder_repo_without_a_remote_merges_locally(swarm_stack, tmp_path):
    """Local folder auto merge: a no-remote job repo below landing.local_auto is merged, not left for an owner PR."""
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    root = point_root(st.root, M)
    parent = tmp_path / "local-jobs"
    repo = mkrepo(parent / "repo")
    assert git(repo, "remote").strip() == ""
    make_branch(repo, "local", [("local.txt", "local\n")])
    add_worktree(root, repo, "local")
    ready(root, "local")
    cfg = {"auto": [], "local_auto": [str(parent)], "tests": {"repo": "true"}}

    out = M.run_tick(root=root, cfg=cfg, now=time.time())

    assert "merged" in out, out
    assert (repo / "local.txt").read_text() == "local\n"
    assert train_state(root, "lane/local-swarm")["state"] == "merged"


def test_the_configured_memory_cap_reaches_the_checkout_jobs_systemd_scope(swarm_stack, tmp_path, monkeypatch, fake_bin):
    """Memory limit: a checkout job's systemd scope carries limits.job_mem_max as MemoryMax."""
    fake_bin.add("opencode", "echo unused\n")
    fake_bin.add("systemctl", "exit 0\n")
    stack = swarm_stack({"plain": lane()}, limits={"job_mem_max": "1536M"})
    root, run = stack.root, stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    from swarm.core import worker
    monkeypatch.setattr(worker, "job_unit", lambda lane_name, task: "swarmjob-" + task["id"])

    spec, err = worker._command("plain", {"id": "memjob", "cwd": str(repo), "brief": "Build the change.\n", "opts": {}},
                                str(repo), "Build the change.\n", 1200)

    assert err is None
    assert spec["mem"] == "1536M"
    assert "systemd-run" in spec["cmd"] and "MemoryMax=1536M" in spec["cmd"]
    assert "MemorySwapMax=0" in spec["cmd"] and "OOMPolicy=continue" in spec["cmd"]


def test_a_host_job_waits_when_memory_headroom_cannot_fit_the_configured_job_cap(swarm_stack, tmp_path, monkeypatch):
    """Memory per job: before a host start, the worker checks free memory against this job's configured cap."""
    stack = swarm_stack({"plain": lane()}, limits={"job_mem_max": "1536M"})
    root, run = stack.root, stack.load("run")
    point_root(root, run)
    repo = mkrepo(tmp_path / "repo")
    seen = []
    monkeypatch.setattr(run, "disk_low", lambda: False, raising=False)
    monkeypatch.setattr(run._offload, "disk_low", lambda: False, raising=False)
    monkeypatch.setattr(run, "sandbox_run", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run, "offload", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run, "host_slot", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(run._offload, "host_slot", lambda *a, **k: True, raising=False)

    def no_headroom(mem):
        seen.append(mem)
        return False

    monkeypatch.setattr(run, "host_mem_ok", no_headroom, raising=False)
    monkeypatch.setattr(run._offload, "host_mem_ok", no_headroom, raising=False)
    task = {"id": "memhold", "cwd": str(repo), "brief": "Build the change.\n", "opts": {}}

    state, got, log = run.run("plain", task)

    assert (state, got, log) == ("held", "-", "-")
    assert seen == ["1536M"]


def test_progress_never_extends_a_job_past_the_hard_time_limit(swarm_stack, tmp_path, monkeypatch):
    """Longest time: output may extend the ordinary deadline, but schedule.hard_limit_s still kills the job."""
    stack = swarm_stack({"plain": lane()})
    root, run = stack.root, stack.load("run")
    point_root(root, run)
    from swarm.core import worker

    clock = [0.0]

    def tick():
        clock[0] += 1.0
        times.append(clock[0])
        return clock[0]

    class Proc:
        pid = 999999
        killed = False

        def wait(self, timeout=None):
            if self.killed:
                return 0
            raise subprocess.TimeoutExpired(["fake"], timeout or 0)

        def poll(self):
            return 0 if self.killed else None

        def kill(self):
            self.killed = True

    class Sampler:
        def __init__(self, pid):
            self.mem_kb, self.cpu_s, self.oom = 0, 0.0, 0

        def start(self):
            pass

        def stop(self):
            pass

    proc = Proc()
    notes, edits, times, killed_at = [], iter(f"edit-{n}" for n in range(1000)), [], []
    monkeypatch.setattr(time, "time", tick)
    monkeypatch.setattr(run, "HARD_LIMIT", 6)
    monkeypatch.setattr(run, "PROGRESS_WINDOW", 2)
    monkeypatch.setattr(run, "POLL", 1)
    monkeypatch.setattr(run, "RATE_ATTEMPTS", 1)
    monkeypatch.setattr(run, "stream_error", lambda *a, **k: False)
    monkeypatch.setattr(worker, "job_popen", lambda *a, **k: proc)
    monkeypatch.setattr(worker, "ResSampler", Sampler)
    def fake_kill(p, unit=None):
        killed_at.append(clock[0])
        p.killed = True

    monkeypatch.setattr(worker, "kill_job", fake_kill)
    monkeypatch.setattr(worker, "note", lambda *cells: notes.append(cells))
    monkeypatch.setattr(worker, "note_resources", lambda *a, **k: None)
    monkeypatch.setattr(worker._execute, "activity", lambda path: next(edits))
    log = root / "out" / "longjob.plain.log"
    spec = {"env": {}, "model": "test/model", "variant": None, "tool": "opencode", "L": lane(),
            "cmd": ["fake-never-exits"], "unit": None, "mem": "4G", "tier_plans": [], "base_env": {}, "log": log}
    task = {"id": "longjob", "cwd": str(tmp_path), "brief": "Build the change.\n", "opts": {}}

    tree = (str(tmp_path), str(tmp_path), "lane/longjob-swarm", "")
    result, early = worker._run_attempt("plain", task, tree, str(tmp_path), task["brief"], spec, 3)

    assert early is None
    assert result[1] == 124
    assert proc.killed
    assert any(cells[2] == "extended" for cells in notes), notes
    assert killed_at and killed_at[0] - times[0] == 6, (times[0], killed_at)
