"""Exercise fleet admission and provider selection together under a burst."""
import subprocess
from types import SimpleNamespace

from conftest import lane


def _repo(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "a.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"], check=True)
    return repo


def test_burst_reserves_deny_and_host_slots(swarm_stack, tmp_path, monkeypatch):
    import os, time
    st = swarm_stack({"normal": lane(cap=8)}, schedule={"total": 5, "host_reserve": 2, "load_stop": 12, "load_resume": 9},
                     tick={"offload_load": -1}, agent37={"pool_max": 49}, sandbox={"provider": ["ssh", "agent37"], "ssh": {"deny": ["restricted"]}})
    run = st.load("run")
    from swarm.boxes import offload
    repo = _repo(tmp_path)
    monkeypatch.setattr(os, "getloadavg", lambda: (32., 0., 0.))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    monkeypatch.setattr(run.sandbox_ssh, "load_reading", lambda: dict(load=29, cores=12, inflight=0))
    monkeypatch.setattr(run.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(run.A37_SLOTS, "held", 8)
    monkeypatch.setattr(run, "mem_ok", lambda: True)
    monkeypatch.setattr(run, "host_mem_ok", lambda *a: True)
    monkeypatch.setattr(run, "host_floor", lambda: run.active["normal"] >= 4)
    for i, name in enumerate(["one", "two", "three", "four", "restricted", "local"]):
        path = tmp_path / name
        subprocess.run(["git", "clone", "-q", str(repo), str(path)], check=True)
        f = st.root / "queue" / f"{name}.md"
        pin = "where: host\nhost_why: needs systemctl\n" if name == "local" else ""
        f.write_text(f"cwd: {path}\nlane: any\n{pin}\nFix the parser bug in a.txt and commit.\n")
        os.utime(f, (time.time() - 60 + i,) * 2)
    run.cap["normal"] = 8
    for name in ("one", "two", "three", "restricted", "local"):
        task = run._claim("normal", "test")
        assert task and task["id"] == name, (task, run.refuse_why)
        if name != "local":
            assert task["box_only"]
            tree = (task["cwd"], task["cwd"], None, None)
            job = offload.BoxRun("normal", task, tree, False, None, None)
            assert [p.name for p in offload._provider_order(job, None, False)] == ["agent37"]
        else:
            assert task["host_floor"]
    assert run._claim("normal", "test") is None


def test_async_load_reservations_survive_refresh(swarm_stack, monkeypatch):
    import threading
    ssh = swarm_stack({"x": lane()}, sandbox={"ssh": {"host": "box.test", "slots": 12}}).load("run").sandbox_ssh
    target = tuple(ssh._ssh_base())
    monkeypatch.setattr(ssh, "_load", {"target": target, "thread": threading.current_thread(), "result": None})
    monkeypatch.setattr(ssh.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="11.0 0 0 2/5 4\n12\n", returncode=0))
    assert not ssh.available()
    ssh._load_refresh(target)
    assert ssh.reserve_start() and not ssh.reserve_start()
    ssh._load_refresh(target)
    admitted = []
    thread = threading.Thread(target=lambda: admitted.append(ssh.reserve_start()))
    thread.start()
    thread.join()
    assert admitted == [False], "a refresh during setup cannot release reserved headroom"
    ssh.release_slot()
    assert ssh.available()
    ssh._load["at"] -= 31
    assert not ssh.available()
    ssh._load_refresh(target)
    def timeout(*a, **kw): raise subprocess.TimeoutExpired("ssh", kw["timeout"])
    monkeypatch.setattr(ssh.subprocess, "run", timeout)
    ssh._load_refresh(target)
    assert not ssh.available()


def test_cold_cache_does_not_wait_for_ssh(swarm_stack, monkeypatch):
    import threading
    ssh = swarm_stack({"x": lane()}, sandbox={"ssh": {"host": "box.test"}}).load("run").sandbox_ssh
    monkeypatch.setattr(ssh, "_load", {})
    started, release = threading.Event(), threading.Event()
    def read(target):
        assert threading.current_thread() is not threading.main_thread()
        started.set()
        release.wait(2)
        return 29, 12
    monkeypatch.setattr(ssh, "_read_load", read)
    monkeypatch.setattr(ssh, "_load_loop", ssh._load_refresh)
    assert not ssh.available() and started.wait(1)
    assert not ssh.available()
    release.set()
    ssh._load["thread"].join()
    assert ssh._load["result"] == (29, 12)


def test_filter_before_claim_and_free_capacity(swarm_stack, monkeypatch, tmp_path):
    lanes = {name: lane(tool=name) for name in ("codex", "devin")}
    lanes["keyed"] = lane(key="env:LOCAL_ONLY", base_url="https://example.test")
    lanes["free"] = lane(billing="free", boxes_only=True, privacy="public")
    st = swarm_stack(lanes, agent37={"pool_max": 4}, bounds={"free": [1, 4]}, schedule={"total": 4})
    run = st.load("run")
    repo = _repo(tmp_path)
    task = dict(id="fix", cwd=str(repo), opts={}, brief="Fix the parser.")
    monkeypatch.setattr(run.sandbox_ssh, "signed_in", lambda _: False)
    monkeypatch.setattr(run.sandbox_ssh, "available", lambda: False)
    monkeypatch.setattr(run.sandbox_a37, "available", lambda: True)
    for name in ("devin", "codex", "keyed"):
        assert not run.box_guards(name)
        assert not run.offload_why(name, task)
    assert not run.box_candidate("free", task)
    monkeypatch.setattr(run, "PUBLIC", [str(repo)])
    assert run.box_candidate("free", task)
    assert not run.box_candidate("free", dict(task, opts={"privacy": "private"}))
    assert not run.box_candidate("free", dict(task, opts={"where": "host", "host_why": "needs gpu"}))
    run.active["free"] = 1
    monkeypatch.setattr(run, "used_up", lambda L, k: k != "free")
    assert run.slot_cap("free") == 4
    with monkeypatch.context() as config:
        config.setitem(run.R, "sandbox", {"provider": ["ssh"]})
        assert not run.box_available() and not run.box_slot_free("free")
        assert run.slot_cap("free") == 1
    monkeypatch.setattr(run.sandbox_a37, "available", lambda: False)
    assert run.slot_cap("free") == 1
    assert not run.box_candidate("free", task)
