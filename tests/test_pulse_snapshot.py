"""The ops tick's one status snapshot: written atomically every tick, printed by swarm pulse in under 2 s."""
import datetime as dt
import types

from swarm import cli
from swarm.addons import pulse as P


def test_status_snap_duty_writes_the_snapshot_atomically(tmp_path):
    calls = {}
    def put(name, text):
        calls[name] = text
        tmp = tmp_path / f".{name}.{id(text)}.tmp"
        tmp.write_text(text)
        import os
        os.replace(tmp, tmp_path / name)
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, put=put, sw=types.SimpleNamespace(load=lambda: {"lanes": {}}))
    line = P.status_snap({}, env=env)
    assert line == ""
    text = calls["PULSE_SNAPSHOT.md"]
    assert (tmp_path / "PULSE_SNAPSHOT.md").read_text() == text
    for section in ("queue:", "lanes:", "holds:", "landing backlog:", "telemetry age:", "top CPU processes by name:", "input ages (min):"):
        assert section in text


def test_status_snap_dry_changes_nothing(tmp_path):
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=True, put=lambda n, t: (_ for _ in ()).throw(AssertionError("dry wrote")), sw=types.SimpleNamespace(load=lambda: {}))
    assert P.status_snap({}, env=env) == "dry: would write PULSE_SNAPSHOT.md"


def test_pulse_prints_the_snapshot_file_without_fresh(tmp_path, monkeypatch, capsys):
    (tmp_path / "PULSE_SNAPSHOT.md").write_text("queue: 3 queued\nsnapshot 2026-12-29T00:00Z\n")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    a = types.SimpleNamespace(json=False, lane=None, hours=24, fresh=False)
    cli.cmd_pulse(a)
    out = capsys.readouterr().out
    assert out.startswith("queue: 3 queued\nsnapshot 2026-12-29T00:00Z\n")
    assert "snapshot age 0 min" in out


def test_pulse_fresh_keeps_the_live_path(tmp_path, monkeypatch, capsys):
    (tmp_path / "PULSE_SNAPSHOT.md").write_text("queue: 3 queued\n")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    seen = {}
    def fake_main(argv):
        seen["argv"] = argv
        print("live picture")
    monkeypatch.setattr(P, "main", fake_main)
    monkeypatch.setattr(cli, "pulse", P)
    a = types.SimpleNamespace(json=False, lane=None, hours=None, fresh=True)
    cli.cmd_pulse(a)
    assert seen["argv"] == []
    assert "live picture" in capsys.readouterr().out


def test_ops_tick_runs_status_snap(configure, tmp_path, monkeypatch):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "jload", lambda path, default=None: {})
    monkeypatch.setattr(ops_loop, "put", lambda *a: None)
    ran = []
    def guard(st, duty, day=None):
        ran.append(duty.__name__)
        return ""
    monkeypatch.setitem(vars(ops_loop), "guard_duty", guard)
    monkeypatch.setattr(ops_loop, "log_line", lambda *a: None)
    ops_loop.main()
    assert "status_snap" in ran and ran.index("status_snap") < ran.index("landing")


def test_snapshot_empty_lanes_and_missing_routing_path(tmp_path, monkeypatch):
    from swarm.addons import top as top
    from swarm.core import telemetry as tele
    monkeypatch.setattr(P, "PULSE", {
        "ROOT": tmp_path,
        "routing": types.SimpleNamespace(PATH="", load=lambda: {}),
        "archive_land": types.SimpleNamespace(backlog=lambda *a, **k: None),
        "ready_tsv": "LAND_READY.tsv",
    })
    monkeypatch.setattr(P.sr, "snapshot", lambda *a, **k: {"queue": {"total": 0, "by_lane": {}}, "lanes": {}})
    monkeypatch.setattr(P, "landing_holds", lambda *a, **k: [])
    monkeypatch.setattr(P, "quota_report_rows", lambda *a, **k: (None, None))
    monkeypatch.setattr(P, "cpu_procs", lambda *a: [])
    monkeypatch.setattr(tele, "open_ro", lambda *a, **k: (_ for _ in ()).throw(OSError("no db")))
    now = dt.datetime(2026, 12, 29, tzinfo=dt.timezone.utc)
    lines = P.snapshot_lines(tmp_path, cfg={}, now=now)
    assert "lanes: none" in lines
    ages = next(l for l in lines if l.startswith("input ages (min):"))
    assert "routing.json" not in ages


def test_cpu_procs_ignores_reaped_children(monkeypatch):
    import io
    from swarm.addons import top as top
    from swarm.core.jobproc import CLK_TCK
    fields = [0] * 15
    fields[0] = "S"
    fields[11], fields[12], fields[13], fields[14] = 100, 50, 1000, 2000
    line = "42 (foo) " + " ".join(map(str, fields))
    monkeypatch.setattr(P.os, "listdir", lambda p: ["42"])
    monkeypatch.setattr(P, "open", lambda p: io.StringIO(line), raising=False)
    assert top.cpu_procs is P.cpu_procs
    assert top.cpu_procs(10) == [(round(150 / CLK_TCK, 1), "foo")]


def test_main_skips_telemetry_ready_when_snapshot_is_printable(tmp_path, monkeypatch, capsys):
    (tmp_path / "PULSE_SNAPSHOT.md").write_text("queue: 1 queued\n")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    ready = []
    monkeypatch.setattr(cli._telemetry, "ready", lambda: ready.append(1))
    monkeypatch.setattr(cli.sys, "argv", ["swarm", "pulse"])
    cli._main()
    assert ready == []
    out = capsys.readouterr().out
    assert out.startswith("queue: 1 queued\n")
    assert "snapshot age 0 min" in out


def test_main_runs_telemetry_ready_when_snapshot_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    ready = []
    monkeypatch.setattr(cli._telemetry, "ready", lambda: ready.append(1))
    monkeypatch.setattr(cli, "pulse", types.SimpleNamespace(main=lambda args: None))
    monkeypatch.setattr(cli.sys, "argv", ["swarm", "pulse"])
    cli._main()
    assert ready == [1]


def test_cpu_procs_keeps_parentheses_in_a_process_name(monkeypatch):
    import io
    from swarm.addons import pulse as P
    from swarm.core.jobproc import CLK_TCK
    fields = [0] * 15
    fields[0] = "S"
    fields[11] = 100
    line = "42 ((sd-pam)) " + " ".join(map(str, fields))
    monkeypatch.setattr(P.os, "listdir", lambda p: ["42"])
    monkeypatch.setattr(P, "open", lambda p: io.StringIO(line), raising=False)
    assert P.cpu_procs(10) == [(round(100 / CLK_TCK, 1), "(sd-pam)")]
