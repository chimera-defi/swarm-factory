"""Hermetic tests for the local container sandbox provider (Docker / rootless Podman)."""
import contextlib
import io
import os
import pathlib
import stat
import subprocess
import tarfile
import time
import types

import pytest

from conftest import lane, mkrepo
from swarm.boxes import outputs, providers
from swarm.boxes.providers import docker


@pytest.fixture(autouse=True)
def clean_provider_state(monkeypatch):
    docker.PROBE.update(runtime=None, at=0.0, ok=False)
    docker.SLOTS.held = 0
    monkeypatch.setattr(docker, "cfg", lambda k: {
        "runtime": "auto", "image": "swarm-sandbox:latest", "slots": 2,
        "pids_limit": 256, "memory": "2g", "cpus": 2, "workspace": "/workspace",
    }[k])


class FakeRuntime:
    """Stand-in for subprocess.run that records argv, inputs and any env-file contents at call time."""

    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler

    def __call__(self, argv, **kw):
        call = {"argv": list(argv), "kw": dict(kw), "env_files": {}}
        env = {}
        for i, a in enumerate(argv):
            if a == "--env-file" and i + 1 < len(argv):
                p = argv[i + 1]
                st = os.stat(p)
                env[p] = {"mode": stat.S_IMODE(st.st_mode), "text": pathlib.Path(p).read_text()}
        call["env_files"] = env
        self.calls.append(call)
        if self.handler:
            return self.handler(call)
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    def by_sub(self, *parts):
        return [c for c in self.calls if c["argv"][:len(parts)] == list(parts)]


def test_detects_docker_and_falls_back_to_podman(monkeypatch):
    seen = []
    monkeypatch.setattr(docker.shutil, "which", lambda name: seen.append(name) or ("/usr/bin/" + name if name == "docker" else None))
    assert docker.runtime() == "docker" and docker.detect_runtime() == "docker"
    docker.PROBE.update(runtime=None, at=0.0, ok=False)
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    assert docker.runtime() == "podman"
    docker.PROBE.update(runtime=None, at=0.0, ok=False)
    monkeypatch.setattr(docker, "cfg", lambda k: {"runtime": "podman", "image": "img", "slots": 2, "pids_limit": 256,
                                                   "memory": "2g", "cpus": 2, "workspace": "/workspace"}[k])
    assert docker.runtime() == "podman"


def test_missing_runtime_is_unavailable_and_does_not_fail_import(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: None)
    assert docker.runtime() is None
    assert docker.available() is False
    meta = docker.metadata()
    assert meta["runtime"] is None and meta["available"] is False and isinstance(meta["slots"], int)
    with pytest.raises(RuntimeError, match="neither docker nor podman"):
        docker.drs("box", "true")
    monkeypatch.setattr(docker, "cfg", lambda k: "docker" if k == "runtime" else {"image": "img", "slots": 2, "pids_limit": 1, "memory": "1g", "cpus": 1, "workspace": "/w"}[k])
    assert docker.runtime() is None


def test_available_probes_daemon_once(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=0, stdout=b"ok", stderr=b""))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    assert docker.available() is True
    assert docker.available() is True
    assert [c["argv"] for c in fake.calls] == [["docker", "info"]]


def test_open_uses_strict_isolation_and_deletes_secret_env_file(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=0, stdout=b"cid123\n", stderr=b""))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    job = types.SimpleNamespace(task={"id": "job/1"}, env={"TOKEN": "super-secret-value"})
    with docker.open(job) as did:
        assert did.startswith("swarm-job-1-")
        run_calls = fake.by_sub("docker", "run")
        assert len(run_calls) == 1
        argv = run_calls[0]["argv"]
        for flag, value in (("--rm", None), ("--pids-limit", "256"), ("--memory", "2g"), ("--cpus", "2"),
                            ("--workdir", "/workspace"), ("--name", did)):
            assert flag in argv
            if value is not None:
                assert argv[argv.index(flag) + 1] == value
        assert "--env-file" in argv
        assert all("super-secret-value" not in a for a in argv)
        env_calls = run_calls[0]["env_files"]
        assert len(env_calls) == 1
        path, info = next(iter(env_calls.items()))
        assert info["mode"] == 0o600 and info["text"] == "TOKEN=super-secret-value\n"
        assert not os.path.exists(path)
    assert fake.by_sub("docker", "rm", "-f", did)


def test_open_start_failure_force_removes_container_and_env_file(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"no such image"))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    job = types.SimpleNamespace(task={"id": "bad"}, env={"K": "v"})
    with pytest.raises(RuntimeError, match="container sandbox start failed"):
        with docker.open(job):
            pytest.fail("must not yield")
    assert fake.by_sub("podman", "rm", "-f")
    assert all(not os.path.exists(p) for c in fake.calls for p in c["env_files"])


def test_drs_env_file_is_private_deleted_and_never_on_argv(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=0, stdout=b"hi\n<<<done>>>\n", stderr=b""))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    rc, text = docker.drs("box1", "echo hi", timeout=10, env={"API_KEY": "secret-abc"})
    assert (rc, text) == (0, "done")
    call = fake.calls[0]
    assert call["argv"][:2] == ["docker", "exec"] and "--env-file" in call["argv"]
    assert all("secret-abc" not in a for a in call["argv"])
    path, info = next(iter(call["env_files"].items()))
    assert info["mode"] == 0o600 and "API_KEY=secret-abc" in info["text"]
    assert not os.path.exists(path)
    # no marker: output and error text come back
    fake.handler = lambda c: types.SimpleNamespace(returncode=3, stdout=b"out\n", stderr=b"err\n")
    assert docker.drs("box1", "false", timeout=10) == (3, "out\nerr\n")


def test_drs_bad_env_name_is_refused_before_running(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime()
    monkeypatch.setattr(docker.subprocess, "run", fake)
    with pytest.raises(RuntimeError, match="cannot set env names"):
        docker.drs("box1", "true", env={"BAD-NAME": "x"})
    with pytest.raises(RuntimeError, match="newline"):
        docker.drs("box1", "true", env={"OK": "a\nb"})
    assert fake.calls == []


def test_drs_timeout_force_removes_container_and_deletes_env_file(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    def handler(call):
        if call["argv"][1] == "rm":
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise subprocess.TimeoutExpired(call["argv"], 5, output=b"partial log", stderr=b"")
    fake = FakeRuntime(handler)
    monkeypatch.setattr(docker.subprocess, "run", fake)
    rc, text = docker.drs("slow-box", "sleep 99", timeout=5, env={"SECRET": "xyz"})
    assert rc == 124 and "partial log" in text
    rm_calls = fake.by_sub("docker", "rm", "-f", "slow-box")
    assert rm_calls, "timeout must force-remove the container"
    env_paths = [p for c in fake.calls for p in c["env_files"]]
    assert env_paths and all(not os.path.exists(p) for p in env_paths)
    assert all("xyz" not in a for c in fake.calls for a in c["argv"])


def test_drs_error_force_removes_container(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    def handler(call):
        if call["argv"][1] == "rm":
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise OSError("daemon gone")
    monkeypatch.setattr(docker.subprocess, "run", FakeRuntime(handler))
    with pytest.raises(RuntimeError, match="container sandbox command failed"):
        docker.drs("gone", "true")
    assert docker.subprocess.run.calls[-1]["argv"] == ["docker", "rm", "-f", "gone"]


def test_put_and_get_roundtrip_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    uploaded = {}
    def handler(call):
        argv = call["argv"]
        if argv[1] == "exec" and "-i" in argv:
            uploaded["data"] = call["kw"]["input"]
            uploaded["cmd"] = argv[-1]
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if argv[1] == "exec" and "cat " in argv[-1]:
            return types.SimpleNamespace(returncode=0, stdout=b"\x00raw-bytes\n", stderr=b"")
        return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    fake = FakeRuntime(handler)
    monkeypatch.setattr(docker.subprocess, "run", fake)
    assert docker.put("box", "/tmp/dir/file.bin", b"\x00\x01data") is True
    assert uploaded["data"] == b"\x00\x01data" and "mkdir -p /tmp/dir" in uploaded["cmd"]
    local = tmp_path / "in.bin"; local.write_bytes(b"from-path")
    docker.put("box", "/tmp/x", local)
    assert uploaded["data"] == b"from-path"
    assert docker.get("box", "/tmp/out.patch") == b"\x00raw-bytes\n"
    fail = FakeRuntime(lambda c: types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"missing"))
    monkeypatch.setattr(docker.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="download failed"):
        docker.get("box", "/nope")


def test_patch_and_files_are_compatible_with_outputs(monkeypatch, tmp_path):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    repo = tmp_path / "repo"; repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    git("init", "-b", "main"); git("config", "user.email", "t@t"); git("config", "user.name", "t")
    (repo / "a.txt").write_text("one\n")
    git("add", "a.txt"); git("commit", "-m", "base")
    (repo / "a.txt").write_text("one\ntwo\n")
    patch = subprocess.run(["git", "-C", str(repo), "diff", "--binary"], capture_output=True, check=True).stdout
    git("checkout", "--", "a.txt")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"collected\n"
        ti = tarfile.TarInfo("out/report.txt"); ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    archive = buf.getvalue()

    blobs = {"/tmp/job.patch": patch, "/tmp/job.files.tgz": archive}
    real_run = subprocess.run
    def handler(c):
        if c["argv"][0] != "docker":
            return real_run(c["argv"], **c["kw"])
        return types.SimpleNamespace(returncode=0, stdout=next(v for k, v in blobs.items() if k in c["argv"][-1]), stderr=b"")
    monkeypatch.setattr(docker.subprocess, "run", FakeRuntime(handler))
    got_patch = docker.get("box", "/tmp/job.patch")
    got_files = docker.get("box", "/tmp/job.files.tgz")
    assert hungry_patch(got_patch) and got_patch == patch
    err = outputs.apply_patch(str(repo), got_patch, [], lambda p, rev: subprocess.run(["git", "-C", p, "reset", "--hard", rev], capture_output=True))
    assert err == "" and (repo / "a.txt").read_text() == "one\ntwo\n"
    dest = tmp_path / "files"
    outputs.extract_files(got_files, dest)
    assert (dest / "out" / "report.txt").read_text() == "collected\n"


def hungry_patch(patch):
    return b"diff --git" in patch


def test_delete_force_removes_container(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    assert docker.delete("swarm-job-1-abcd") is True
    assert fake.by_sub("docker", "rm", "-f", "swarm-job-1-abcd")
    from swarm.boxes import providers as registry
    docker_provider = registry.load()[0]["docker"]
    assert docker_provider.delete and docker_provider.delete("swarm-job-2") is True


def test_docker_argv_never_has_a_key_value_or_a_host_mount(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    fake = FakeRuntime(lambda c: types.SimpleNamespace(returncode=0, stdout=b"ok\n<<<done>>>\n", stderr=b""))
    monkeypatch.setattr(docker.subprocess, "run", fake)
    job = types.SimpleNamespace(task={"id": "sec/1"}, env={"API_KEY": "top-secret-value", "OTHER": "another-secret"})
    with docker.open(job) as did:
        docker.drs(did, "echo hi", timeout=10, env={"API_KEY": "top-secret-value"})
        docker.put(did, "/workspace/x", b"data")
        docker.get(did, "/workspace/x")
    assert fake.calls
    mount_flags = {"-v", "--volume", "--mount", "--bind", "--device", "--privileged"}
    for call in fake.calls:
        argv = call["argv"]
        assert all("top-secret-value" not in a and "another-secret" not in a for a in argv), argv
        assert not (mount_flags & set(argv)), argv
        assert not any(a.startswith(("type=bind", "source=")) or ":/" in a for a in argv), argv


def test_provider_registry_contract_and_slot_cap(monkeypatch):
    monkeypatch.setattr(docker.shutil, "which", lambda name: None)
    found, broken = providers.load()
    assert "docker" in found and "docker" not in broken
    p = found["docker"]
    assert p.name == "docker" and hasattr(p.backend, "drs") and p.backend.metadata()["name"] == "docker"
    for attr in ("available", "open", "slot_free", "take", "give", "ready"):
        assert hasattr(p, attr), attr
    for attr in ("drs", "put", "get", "metadata", "slots"):
        assert hasattr(p.backend, attr), attr
    assert p.PRIVATE is True and p.OFFLOAD is True and p.ENV is True and p.SURVIVES_RESTART is False
    assert isinstance(p.slots(), int) and p.slots() == 2
    assert docker.metadata()["name"] == "docker" and docker.metadata()["isolation"]["rm"] is True
    assert docker.take() is True and docker.take() is True and docker.take() is False
    assert docker.slot_free() is False
    docker.give()
    assert docker.slot_free() is True and docker.take() is True
    docker.give(); docker.give()
    assert docker.SLOTS.held == 0


def _fake_docker(**kw):
    state = {"free": True}
    p = types.SimpleNamespace(name="docker", OFFLOAD=True, PRIVATE=True, SURVIVES_RESTART=False,
                              available=lambda: True, slot_free=lambda: state["free"], ready=lambda job: True,
                              take=lambda: True, give=lambda: None, _state=state, backend=types.SimpleNamespace())
    for k, v in kw.items(): setattr(p, k, v)
    return p


def _docker_only_stack(swarm_stack, monkeypatch, tmp_path, provider):
    st = swarm_stack({"free": lane()}, sandbox={"provider": ["docker"]})
    r = st.load("run")
    off = st.load("swarm.boxes.offload")
    monkeypatch.setattr(off.providers, "load", lambda *a, **k: ({"docker": provider}, {}))
    monkeypatch.setattr(off.agent37, "key", lambda: None)
    monkeypatch.setattr(off.agent37, "available", lambda: False)
    monkeypatch.setattr(off.agent37, "opencode_cmd", lambda *a, **k: "cmd")
    monkeypatch.setattr(r.sandbox_ssh, "host", lambda: "")
    repo = mkrepo(tmp_path / "repo")
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return st, r, off, repo, (str(repo), str(repo), "lane/x-swarm", head)


def test_docker_only_machine_reports_boxes_configured(swarm_stack, monkeypatch, tmp_path):
    st, r, off, repo, tree = _docker_only_stack(swarm_stack, monkeypatch, tmp_path, _fake_docker())
    assert off.boxes_configured() is True


@pytest.mark.parametrize("case", ["down", "full", "private-ssh", "drain-expired", "public-only", "paused-full", "paused-alone"])
def test_heavy_wait_requires_a_reachable_eligible_full_pool(swarm_stack, monkeypatch, tmp_path, case):
    p = _fake_docker(available=lambda: case != "down", PRIVATE=case != "public-only")
    p._state["free"] = case == "drain-expired"
    st, r, off, repo, tree = _docker_only_stack(swarm_stack, monkeypatch, tmp_path, p)
    monkeypatch.setattr(r.sandbox_ssh, "allowed", lambda path: True)
    task = {"id": "fix-wait", "cwd": str(repo), "opts": {}, "brief": "Run the whole test suite."}
    if case.startswith("paused"):
        monkeypatch.setitem(off.pools.R["sandbox"], "provider", ["agent37"] + (["docker"] if case == "paused-full" else []))
        monkeypatch.setitem(off.pools.paused, "agent37", time.time() + 300)
        monkeypatch.setattr(off.agent37, "key", lambda: True)
        monkeypatch.setattr(off.agent37, "available", lambda: True)
        monkeypatch.setattr(off.A37_SLOTS, "free", lambda: case == "paused-full")
    if case in ("private-ssh", "public-only"):
        task["opts"]["privacy"] = "private"
    if case == "private-ssh":
        monkeypatch.setitem(off.pools.R["sandbox"], "provider", ["ssh", "docker"])
        monkeypatch.setattr(r.sandbox_ssh, "host", lambda: "box")
        monkeypatch.setattr(r.sandbox_ssh, "available", lambda: True)
        monkeypatch.setattr(r.sandbox_ssh, "slot_free", lambda: True)
        monkeypatch.setattr(off.mirror, "lane_may", lambda lane: True)
        assert off.ssh_first("free", task, tree)
    if case == "drain-expired":
        (st.root / "DRAIN").write_text("restart\n")
        monkeypatch.setattr(r, "drain_bound_reached", lambda: True)
        assert off.box_slot_free("free")
    assert off.heavy_host_hold("free", task, tree) is (case in ("full", "paused-full"))


def test_private_brief_offloads_to_docker_without_agent37(swarm_stack, monkeypatch, tmp_path):
    provider = _fake_docker()
    st, r, off, repo, tree = _docker_only_stack(swarm_stack, monkeypatch, tmp_path, provider)
    task = {"id": "fix-1", "cwd": str(repo), "opts": {"privacy": "private"}, "brief": "Fix a.txt and run the whole test suite.\n"}
    assert off.a37_only(task, tree) is True
    assert off.offload_why("free", task, tree) == "big brief"
    provider._state["free"] = False
    assert off.heavy_host_hold("free", task, tree) is True, "a full Docker pool holds a heavy private brief"


def test_offload_runs_on_docker_when_agent37_is_paused(swarm_stack, monkeypatch, tmp_path):
    st, r, off, repo, tree = _docker_only_stack(swarm_stack, monkeypatch, tmp_path, _fake_docker())
    monkeypatch.setitem(off.pools.paused, "agent37", time.time() + 300)
    calls = []
    def once(name, task, tree, log, fresh, **kw):
        calls.append(fresh)
        (repo / "a.txt").write_text("base\nbox change\n")
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "box change"], check=True)
        log.write_text("sandbox docker box rc=0\n")
        return "ok", "kept", log.name
    monkeypatch.setattr(off, "sandbox_once", once)
    brief = "Fix a.txt and run the whole test suite.\n"
    task = {"id": "fix-2", "cwd": str(repo), "brief": brief, "opts": {}}
    got = off.offload("free", task, tree, brief, 60)
    assert got and got[0] == "ok" and calls == [False], "a paused Agent37 does not block a free Docker slot"


def test_restart_drain_skips_providers_that_do_not_survive_restart(swarm_stack, monkeypatch, tmp_path):
    st, r, off, repo, tree = _docker_only_stack(swarm_stack, monkeypatch, tmp_path, _fake_docker())
    assert off.box_available() is True and off.box_slot_free("free") is True
    (st.root / "DRAIN").write_text("restart\n")
    assert off.box_available() is False
    assert off.box_slot_free("free") is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
