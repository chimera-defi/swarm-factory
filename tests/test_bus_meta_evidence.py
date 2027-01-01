"""Every script bus post carries meta evidence naming its sender and trigger script."""
import json
import pathlib
import types

import swarm.core.notify as notify


def _meta(cmd):
    i = cmd.index("--evidence-json")
    return json.loads(cmd[i + 1])


def _assert_meta(cmd, sender):
    assert cmd[cmd.index("--sender") + 1] == sender
    assert _meta(cmd) == [{"type": "meta", "value": {"name": sender, "trigger": "script"}}]


def test_notify_post_bus_sends_script_meta_evidence(tmp_path, monkeypatch):
    calls = []
    cp = notify.subprocess.CompletedProcess
    monkeypatch.setattr(notify, "BUS", pathlib.Path(tmp_path / "bus" / "bin" / "bus_cli.py"))
    monkeypatch.setattr(notify._config, "successor", lambda x: x)
    monkeypatch.setattr(notify, "bus_recipient", lambda x: x)
    monkeypatch.setattr(notify, "run_notice", lambda cmd, **kw: calls.append(list(cmd)) or cp(cmd, 0, stdout="{}", stderr=""))
    assert notify.post_bus("summary", "key", to="alice", sender="swarm-notify-test")
    _assert_meta(calls[-1], "swarm-notify-test")


def test_ops_loop_post_sends_script_meta_evidence(tmp_path, monkeypatch):
    import swarm.ops_loop as ops_loop
    bus = tmp_path / "bus" / "bin" / "bus_cli.py"
    calls = []
    monkeypatch.setattr(ops_loop.recipient, "BUS", bus)
    monkeypatch.setattr(ops_loop.recipient, "bus_recipient", lambda x: x)
    monkeypatch.setattr(ops_loop.recipient._config, "successor", lambda x: x)
    monkeypatch.setattr(ops_loop.recipient, "notice_blocked", lambda cmd: False)
    monkeypatch.setattr(ops_loop, "run", lambda *a, **k: calls.append(list(a)) or (0, ""))
    assert ops_loop.post({}, "alice", "hello")
    _assert_meta(calls[-1], "swarm-ops-loop")


def test_post_stuck_sends_script_meta_evidence(monkeypatch):
    import swarm.core.execute as execute
    calls = []
    cp = notify.subprocess.CompletedProcess
    monkeypatch.setattr(execute, "_submitter", lambda task: "alice")
    monkeypatch.setattr(execute, "_run", types.SimpleNamespace(BUS="/tmp/bus_cli.py", recipient=notify))
    monkeypatch.setattr(notify, "bus_recipient", lambda x: x)
    monkeypatch.setattr(notify, "run_notice", lambda cmd, **kw: calls.append(list(cmd)) or cp(cmd, 0, stdout="", stderr=""))
    execute._post_stuck({"id": "t1", "cwd": "/tmp", "brief": "task: t1"}, "noop-stuck-t1", "stuck text")
    _assert_meta(calls[-1], "swarm-run")


def test_tick_stuck_post_sends_script_meta_evidence(tmp_path, monkeypatch):
    import swarm.cli as sw
    calls = []
    bus = tmp_path / "bus" / "bin" / "bus_cli.py"
    monkeypatch.setattr(sw, "ROOT", tmp_path)
    (tmp_path / "STUCK.md").write_text("one\ntwo\n")
    (tmp_path / "tick.json").write_text(json.dumps({"stuck": 0, "round": ""}))
    (tmp_path / "LAND_READY.tsv").write_text("")
    monkeypatch.setattr(sw._config, "site_path", lambda key: bus if key == "bus" else None)
    monkeypatch.setattr(sw._config, "site", lambda key: "launcher-a" if key == "launcher" else "")
    monkeypatch.setattr(sw.recipient, "bus_recipient", lambda x: x)
    monkeypatch.setattr(sw.recipient, "run_notice", lambda cmd, **kw: calls.append(list(cmd)))
    monkeypatch.setattr(sw, "cmd_land", lambda a: None)
    monkeypatch.setattr(sw, "cmd_nudge", lambda a: None)
    monkeypatch.setattr(sw, "cmd_status", lambda a: None)
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: None)
    sw._cmd_tick(types.SimpleNamespace())
    _assert_meta(calls[-1], "swarm-tick")
