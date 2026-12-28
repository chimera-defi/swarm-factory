"""A reachable SSH server with a free slot is tried before a billed box even at load/core >= SSH_FULL_LOAD."""
import subprocess
import time

from conftest import lane


def test_free_slot_reachable_ssh_is_not_passed_over_at_full_load(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane()}, sandbox={"provider": ["ssh", "agent37"], "ssh": {"host": "box.test", "slots": 2}})
    run = st.load("run")
    offload = st.load("swarm.boxes.offload")
    ssh = run.sandbox_ssh
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    monkeypatch.setattr(ssh, "load_reading", lambda: dict(load=99.0, cores=12, inflight=0))
    monkeypatch.setattr(ssh, "_probe", {"host": "box.test", "at": time.time(), "ok": True})
    monkeypatch.setattr(run.sandbox_a37, "available", lambda: True)
    task = {"id": "spill1", "cwd": str(repo), "brief": "b\n", "opts": {}}
    tree = ("repo", str(repo), "br", "head")
    job = offload.BoxRun("free", task, tree, False, None, None)
    order = offload._provider_order(job, None, False)
    assert [p.name for p in order][0] == "ssh", order
    assert offload.ssh_first("free", task, tree), "a free slot on the reachable server must not be passed over for billed boxes"
