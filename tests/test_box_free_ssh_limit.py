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


def test_ssh_admits_a_job_above_load_only_when_it_takes_new_jobs(swarm_stack, monkeypatch):
    from conftest import lane
    st = swarm_stack({"other": lane(model="o/m", gateway="og")}, sandbox={"provider": ["ssh", "agent37"]})
    run = st.load("run")
    from swarm.boxes import offload
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: False)
    monkeypatch.setattr(run.sandbox_ssh, "takes_new_job", lambda: True)
    assert offload.ssh_admit()
    monkeypatch.setattr(run.sandbox_ssh, "takes_new_job", lambda: False)
    assert not offload.ssh_admit()


def test_free_reset_is_the_named_wait_or_the_next_utc_midnight(swarm_stack):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")})
    st.load("run"); pools = st.load("swarm.core.pools")
    assert pools.free_reset("Free usage limit reached", now=86400 * 10 + 5) == 86400 * 11 + 60
    assert pools.free_reset("Free usage limit reached. Resets in 2 hours", now=1000) == 1000 + 7200 + 10


def test_an_agent37_free_limit_leaves_the_lane_on_ssh(swarm_stack):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"]})
    run = st.load("run")
    from swarm.boxes import offload
    pools = st.load("swarm.core.pools")
    pools.limit_box("free", "agent37")
    pools.save_pauses(); pools.paused.clear(); pools.load_pauses()
    assert pools.box_limited("free", "agent37"), "the box hold outlives a restart"
    assert not offload.other_box_open("free", {"id": "x", "opts": {}}, None, "ssh"), "both kinds used up: hold the lane"


def test_a_plain_final_free_limit_error_is_a_quota_on_the_host(swarm_stack):
    from conftest import lane
    st = swarm_stack({"free": lane(tool="opencode", model="opencode/x-free", gateway="g", cost="free")})
    run = st.load("run")
    task = {"id": "plain", "opts": {}}
    assert run.quota_check(task, "free", "Error: Free usage limit reached.", 1, "opencode/x-free")
    run._execute.quota_hold("free", task, task["quota_line"])
    assert run.pools.hold_causes.get("free") == "free-limit" and not run.pools.paused.get("g"), "a lane hold, not a credit hold on the gateway"


def test_a_free_limit_on_one_box_kind_sends_the_job_to_the_other(swarm_stack, monkeypatch):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"]})
    st.load("run")
    from swarm.boxes import offload
    pools = st.load("swarm.core.pools")
    monkeypatch.setattr(offload, "ssh_may", lambda *a: True)
    line = "Error: Free usage limit reached."
    assert offload.box_free_limit("free", {"id": "a", "opts": {}}, ("r", "t"), "agent37", line)
    assert pools.box_limited("free", "agent37")
    assert not offload.box_free_limit("free", {"id": "a", "opts": {}}, ("r", "t"), "ssh", line), "both used up"
    assert not offload.box_free_limit("free", {"id": "a", "opts": {"ssh_only": True}}, ("r", "t"), "ssh", line)


def test_a_free_limit_with_a_402_status_is_not_credit_and_keeps_its_named_reset(swarm_stack):
    from conftest import lane
    st = swarm_stack({"free": lane(tool="opencode", model="opencode/x-free", gateway="g", cost="free")})
    run = st.load("run")
    task = {"id": "p", "opts": {}}
    assert run.quota_check(task, "free", "Error: HTTP 402 Free usage limit reached.", 1, "opencode/x-free")
    assert not run.pools.paused.get("g") and not run.pools.paused.get("free"), "no credit hold"
    assert "2 hours" in run.free_limit_line("Error: Free usage limit reached.\n  Resets in 2 hours", "free", "opencode/x-free")
    assert not run.free_limit_line("Error: providerID=opencode modelID=other Free usage limit reached.", "free", "opencode/x-free")


def test_a_full_agent37_pool_does_not_hold_the_lane(swarm_stack, monkeypatch):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")}, agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"]})
    st.load("run")
    from swarm.boxes import offload
    monkeypatch.setattr(offload.agent37, "available", lambda: True)
    monkeypatch.setattr(offload.A37_SLOTS, "free", lambda: False)
    assert offload.box_free_limit("free", {"id": "a", "opts": {}}, None, "ssh", "Error: Free usage limit reached.")


def test_an_agent37_limit_holds_the_lane_when_ssh_is_not_a_candidate(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"free": lane(model="f/m", gateway="g")},
                     agent37={"pool_max": 1}, sandbox={"provider": ["ssh", "agent37"]})
    run = st.load("run")
    from swarm.boxes import agent37, offload
    pools = st.load("swarm.core.pools")
    repo, wt = _repo_with_worktree(tmp_path)
    pools.limit_box("free", "agent37")
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: False)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda tree: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(agent37, "available", lambda: True)
    monkeypatch.setattr(offload.A37_SLOTS, "free", lambda: True)
    assert not offload.box_slot_free("free"), "a lane limited on agent37 does not see its free pool slot"
    task = {"id": "a", "cwd": str(wt), "brief": "x\n", "opts": {}}
    tree = (str(repo), str(wt), "lane/job-swarm", "HEAD")
    assert not offload.box_candidate("free", task, tree), "the limited agent37 cannot make the brief a box candidate"
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0, 0, 0))
    assert offload.offload_why("free", task, tree) == ""
    assert not offload.box_free_limit("free", task, tree, "ssh", "Error: Free usage limit reached."), "both kinds limited: hold the lane"


def test_ssh_only_brief_waits_while_ssh_is_above_the_load_ceiling(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    st = swarm_stack({"other": lane(model="o/m", gateway="og")}, agent37={"pool_max": 1},
                     sandbox={"provider": ["ssh", "agent37"], "run_timeout_s": 60})
    run = st.load("run")
    from swarm.boxes import offload
    repo, wt = _repo_with_worktree(tmp_path)
    tree = (str(repo), str(wt), "lane/job-swarm", "HEAD")
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0, 0, 0))
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: False)
    monkeypatch.setattr(run.sandbox_ssh, "takes_new_job", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "slot_free", lambda: True)
    monkeypatch.setattr(run.sandbox_ssh, "allowed", lambda path: True)
    monkeypatch.setattr(offload.agent37, "available", lambda: True)
    task = {"id": "sshonly-wait-1", "cwd": str(wt), "brief": "x\n", "opts": {"run": "true", "ssh_only": True}}
    assert not offload.ssh_admit(task), "reservation test refuses: the brief is not admitted"
    assert offload.offload_why("other", task, tree) == "", "an ssh_only brief waits in the queue; agent37 room is not a reason to claim it"
    assert offload.box_take("other") is None
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: True)
    assert offload.offload_why("other", task, tree) == "ssh slot free", "once the box reserves, the brief is claimed for it"
