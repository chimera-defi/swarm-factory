"""A job's check runs on the box through boxrun when a box is available, else on the host."""
import subprocess
from types import SimpleNamespace
from conftest import lane, point_root


def test_output_gate_runs_its_check_on_box_and_falls_back_to_host(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = tmp_path / "repo"; repo.mkdir()
    cmd = "python3 -m pytest tests/test_x.py -q"
    task = {"id": "chk-1", "cwd": str(repo), "brief": "fix it\n", "opts": {"check": cmd}, "t_start": 1}
    calls, replies = [], []

    def fake_run(argv, **kw):
        calls.append((argv, kw.get("cwd")))
        return replies.pop(0)

    monkeypatch.setattr(run.gates, "subprocess", SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL))

    replies.append(SimpleNamespace(returncode=0, stdout="1 passed\n", stderr=""))
    assert run.output_gate(task, "ok") is None
    assert calls == [(["boxrun", str(repo), "uv run --frozen --with pytest python -m pytest tests/test_x.py -q"], None)]

    calls.clear(); replies.extend([SimpleNamespace(returncode=75, stdout="", stderr="no box user\n"), SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")])
    assert run.output_gate(task, "ok") is None
    assert calls[0][0][:2] == ["boxrun", str(repo)]
    assert calls[1] == (cmd, str(repo))

    calls.clear(); replies.append(SimpleNamespace(returncode=1, stdout="1 failed\n", stderr=""))
    assert run.output_gate(task, "ok") == "fail check_failed"
    assert len(calls) == 1


def test_output_gate_falls_back_to_host_when_the_box_lacks_a_module_or_lockfile(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = tmp_path / "repo"; repo.mkdir()
    cmd = "python3 -m pytest tests/test_x.py -q"
    task = {"id": "chk-gap", "cwd": str(repo), "brief": "fix it\n", "opts": {"check": cmd}, "t_start": 1}
    calls, replies = [], []

    def fake_run(argv, **kw):
        calls.append((argv, kw.get("cwd")))
        return replies.pop(0)

    monkeypatch.setattr(run.gates, "subprocess", SimpleNamespace(run=fake_run, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL))
    for gap in ("ModuleNotFoundError: No module named 'pytest'\n", "error: Unable to find lockfile\n"):
        calls.clear(); replies.extend([SimpleNamespace(returncode=1, stdout=gap, stderr=""), SimpleNamespace(returncode=0, stdout="1 passed\n", stderr="")])
        assert run.output_gate(task, "ok") is None, gap
        assert calls[0][0][:2] == ["boxrun", str(repo)]
        assert calls[1] == (cmd, str(repo)), "the host re-runs a box environment gap"
