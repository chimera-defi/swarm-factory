"""The ssh box refusal names which it is: full by load with the numbers, unreachable, or no reading."""
import types
from swarm.boxes import offload
from swarm.boxes import ssh as ssh_mod


def test_admit_why_full_by_load_names_the_numbers(monkeypatch):
    monkeypatch.setattr(ssh_mod, "host", lambda: "ops@box")
    monkeypatch.setattr(ssh_mod, "load_reading", lambda: {"load": 14.5, "cores": 12, "inflight": 3})
    monkeypatch.setattr(ssh_mod, "cached_down", lambda: "")
    monkeypatch.setattr(ssh_mod, "cfg", lambda k: 14)
    why = ssh_mod.admit_why()
    assert "full by load" in why, why
    for part in ("load 14.50", "inflight 3", "cores 12", "slots 14"):
        assert part in why, why


def test_admit_why_unreachable_when_no_reading_and_down(monkeypatch):
    monkeypatch.setattr(ssh_mod, "host", lambda: "ops@box")
    monkeypatch.setattr(ssh_mod, "load_reading", lambda: None)
    monkeypatch.setattr(ssh_mod, "cached_down", lambda: "ssh box unreachable: exit 255")
    why = ssh_mod.admit_why()
    assert "unreachable" in why and "exit 255" in why, why


def test_admit_why_no_reading_without_a_down_reason(monkeypatch):
    monkeypatch.setattr(ssh_mod, "host", lambda: "ops@box")
    monkeypatch.setattr(ssh_mod, "load_reading", lambda: None)
    monkeypatch.setattr(ssh_mod, "cached_down", lambda: "")
    assert ssh_mod.admit_why() == "ssh box no reading"


def test_admit_why_unavailable_when_no_host(monkeypatch):
    monkeypatch.setattr(ssh_mod, "host", lambda: "")
    assert ssh_mod.admit_why() == "ssh box unavailable (host unset)"


def test_ssh_admit_why_reads_the_ssh_modules_admit_why(monkeypatch):
    stub = types.SimpleNamespace(admit_why=lambda: "ssh box full by load (load 14.50, inflight 3, cores 12, slots 14)")
    monkeypatch.setattr(offload, "_run", types.SimpleNamespace(sandbox_ssh=stub))
    assert offload.ssh_admit_why() == "ssh box full by load (load 14.50, inflight 3, cores 12, slots 14)"


def test_ssh_admit_why_falls_back_without_the_ssh_admit_why(monkeypatch):
    import swarm.boxes.offload as off
    monkeypatch.setattr(off, "_run", types.SimpleNamespace(sandbox_ssh=types.SimpleNamespace()))
    assert off.ssh_admit_why() == "ssh box unavailable"
