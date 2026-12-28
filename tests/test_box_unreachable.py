"""A box that does not answer is not waited for, and the reason says so with ssh's own words but not where the box is."""
import subprocess
import types

from test_heavy_host_hold import _setup


def _dead(monkeypatch, stderr, rc=255):
    from swarm.boxes import ssh
    monkeypatch.setattr(ssh, "host", lambda: "me@box.example.org")
    monkeypatch.setattr(ssh, "cfg", lambda k: {"admin": "adm", "port": 22, "key": "k"}.get(k, ""))
    monkeypatch.setattr(ssh.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, rc, "", stderr))
    monkeypatch.setitem(ssh._probe, "host", None)
    return ssh


def test_the_reason_keeps_sshs_last_line_without_the_address(monkeypatch):
    ssh = _dead(monkeypatch, "noise\nssh: connect to host box.example.org port 22: Connection refused\r\n")
    assert not ssh.reachable()
    assert ssh.down() == "ssh box unreachable: ssh: connect to host <box> port 22: Connection refused"
    ssh = _dead(monkeypatch, "adm@192.0.2.7: Permission denied (publickey).\n")
    assert not ssh.reachable()
    assert ssh.down() == "ssh box unreachable: <box>: Permission denied (publickey)."
    ssh = _dead(monkeypatch, "", rc=1)
    assert not ssh.reachable() and ssh.down() == "ssh box not ready: jobctl missing"


def test_a_heavy_brief_is_not_held_for_a_box_that_does_not_answer(monkeypatch):
    offload = _setup(monkeypatch)
    ssh = _dead(monkeypatch, "ssh: connect to host box.example.org port 22: Connection refused\n")
    assert not ssh.reachable()  # seed diagnostic cache before scheduling
    offload._run.sandbox_ssh = ssh
    monkeypatch.setattr(ssh, "allowed", lambda p: True)
    monkeypatch.setattr(offload.agent37, "available", lambda: False)
    monkeypatch.setattr(offload, "_own_providers", lambda: [])
    task = {"id": "u-1", "opts": {}, "brief": "run the whole test suite"}
    assert offload.heavy_host_hold("free", task, (None, None, None, None)) is False
    provider = types.SimpleNamespace(ready=lambda job: False, SURVIVES_RESTART=True, PRIVATE=True)
    monkeypatch.setattr(offload.providers, "load", lambda: ({"ssh": provider}, {}))
    job = types.SimpleNamespace(task=task, tree=None)
    try: offload._provider_order(job, ["ssh"], False)
    except RuntimeError as e: assert "ssh: not ready (ssh box unreachable: ssh: connect to host" in str(e) and "example" not in str(e)
    else: raise AssertionError("expected a refusal")
