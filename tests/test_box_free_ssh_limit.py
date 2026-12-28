"""A free-usage limit on the SSH box limits that lane's SSH use only: the order skips ssh for it, keeps ssh for other lanes, and restores it when the hold expires."""
import subprocess
import pytest


def _repo_with_worktree(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "lane/job-swarm", str(wt), "main"], check=True)
    return repo, wt


def test_limited_free_lane_skips_ssh_order(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g"), "other": lane(model="o/m", gateway="og")},
                     agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    run = st.load("run")
    from swarm.boxes import agent37, offload
    pools = st.load("swarm.core.pools")
    repo, wt = _repo_with_worktree(tmp_path)
    seen = []
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", lambda *a, **k: seen.append("ssh") or "ssh-1")
    monkeypatch.setattr(run.sandbox_ssh, "cleanup", lambda did: None)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: seen.append("agent37") or "a37-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    monkeypatch.setattr(offload.job, "run_job", lambda *a, **k: (0, "", "", b""))

    def run_once(lid, lane_name):
        seen.clear()
        task = {"id": lid, "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}}
        offload.sandbox_once(lane_name, task, (str(repo), str(wt), "lane/job-swarm", "HEAD"),
                             st.root / "out" / f"{lid}.log", False, timeout=60, branches=())
        return seen[:]

    pools.limit_box("free", "ssh")
    assert run_once("lim-free-1", "free") == ["agent37"], "the limited lane skips ssh and goes to Agent37"
    assert run_once("lim-other-1", "other") == ["ssh"], "another lane keeps using ssh"
    pools.paused.pop(pools.box_key("free", "ssh"))
    assert run_once("lim-free-2", "free") == ["ssh"], "expiry restores ssh for the lane"


def test_prose_quoting_the_free_limit_does_not_limit_ssh(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"free": lane(tool="opencode", model="f/m", gateway="g")},
                     agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    run = st.load("run")
    from swarm.boxes import agent37, offload
    pools = st.load("swarm.core.pools")
    repo, wt = _repo_with_worktree(tmp_path)
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "take_slot", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "release_slot", lambda: None)
    monkeypatch.setattr(run.sandbox_ssh, "create", lambda *a, **k: "ssh-1")
    monkeypatch.setattr(run.sandbox_ssh, "cleanup", lambda did: None)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(agent37, "create", lambda *a, **k: "a37-1")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", lambda did: None)
    monkeypatch.setattr(run.sandbox_a37, "watch", lambda *a, **k: None)
    monkeypatch.setattr(offload.job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda self: None})()})
    monkeypatch.setattr(offload.job, "run_job", lambda *a, **k: (1, "pytest: FAILED - a review quotes Free usage limit reached\n", "", b""))
    task = {"id": "prose-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true"}, "model_eff": "f/m"}
    state, _, _ = offload.sandbox_once("free", task, (str(repo), str(wt), "lane/job-swarm", "HEAD"), st.root / "out" / "prose-1.log", False, timeout=60, branches=())
    assert state != "requeued" and not pools.box_limited("free", "ssh"), "prose is not a provider limit"
    line = ('timestamp=x level=ERROR run=own message="stream error" providerID=f modelID=m '
            'error.error="AI_APICallError: Free usage limit reached."')
    monkeypatch.setattr(offload.job, "run_job", lambda *a, **k: (1, line, "", b""))
    tree = (str(repo), str(wt), "lane/job-swarm", "HEAD")
    state, _, _ = offload.sandbox_once("free", task, tree, st.root / "out" / "limit.log", False, timeout=60, branches=())
    assert pools.box_limited("free", "ssh")
    assert state == "requeued"
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0, 0, 0))
    assert offload.offload_why("free", task, tree) == "ssh box limited"
