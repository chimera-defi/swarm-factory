"""ops_loop.py runs a pass only for arguments it knows (12-23: --help ran a full real pass)."""
import os

import pytest

from conftest import lane


@pytest.mark.parametrize("argv,code", [(["--help"], 0), (["--hlep"], 2), (["status"], 2), (["--train", "--tune"], 2), (["--d"], 2), (["--tr"], 2)])
def test_other_arguments_run_nothing(swarm_stack, argv, code, capsys):
    o = swarm_stack({"free": lane()}).load("swarm.ops_loop")
    with pytest.raises(SystemExit) as e: o.cli(argv)
    assert e.value.code == code


def test_one_command_dispatches_queue_status_config_and_landing(monkeypatch, tmp_path):
    """One `swarm` command routes queue, status, config (caps/model) and landing (land/train) to their handlers."""
    import sys as _sys
    from swarm import cli
    monkeypatch.setattr(cli, "only_installed", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(cli, "ROOT", tmp_path, raising=False)
    seen = []

    def rec(name):
        return lambda a: seen.append(name)

    for fn in (cli.cmd_queue, cli.cmd_status, cli.cmd_caps, cli.cmd_model, cli.cmd_land, cli.cmd_train):
        monkeypatch.setattr(cli, fn.__name__, rec(fn.__name__), raising=False)
    for argv, want in ((["queue"], "cmd_queue"), (["status"], "cmd_status"), (["caps", "free=2"], "cmd_caps"),
                       (["model", "free=x/y"], "cmd_model"), (["land", "--dry"], "cmd_land"), (["train", "--dry"], "cmd_train")):
        seen.clear()
        monkeypatch.setattr(_sys, "argv", ["swarm", *argv])
        cli._main()
        assert seen == [want], (argv, seen)


def test_every_command_is_a_named_function():
    """The swarm script swaps each handler for its own copy by name; a lambda keeps cli's globals, which have no ROOT."""
    from swarm import cli
    assert [r[0] for r in cli.COMMANDS if getattr(cli, r[2].__name__, None) is not r[2]] == []


def test_known_arguments_pick_their_pass(swarm_stack):
    o = swarm_stack({"free": lane()}).load("swarm.ops_loop")
    assert [o.cli(a) for a in ([], ["--dry"], ["--train"], ["--tune", "--dry"])] == [o.main, o.main, o.land, o.tune]


def test_ls_json_closed_pipe_exits_quietly(swarm_stack):
    import os, pathlib, subprocess, sys
    st = swarm_stack({"free": {"tool": "opencode", "model": "x/y", "cap": 1, "cost": "free", "gateway": "direct", "privacy": "any", "time_limit_s": 60}})
    repo = pathlib.Path(__file__).resolve().parents[1]
    env = {**os.environ, "SWARM_UV_RUN": "1", "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    p = subprocess.Popen([sys.executable, str(repo / "swarm"), "ls", "--json"],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdout.close()
    _out, err = p.communicate()
    assert p.returncode == 0, p.returncode
    assert err == b"", err.decode(errors="replace")


def test_uv_entry_points_and_python3_fallback(tmp_path, swarm_stack):
    import os, pathlib, shutil, subprocess, sys
    st = swarm_stack({"free": {"tool": "opencode", "model": "x/y", "cap": 1, "cost": "free", "gateway": "direct", "privacy": "any", "time_limit_s": 60}})
    repo = pathlib.Path(__file__).resolve().parents[1]
    assert (repo / "pyproject.toml").exists() and (repo / "uv.lock").exists() and (repo / ".python-version").exists()
    pyproject = (repo / "pyproject.toml").read_text()
    assert 'swarm = "swarm.cli:main"' in pyproject and 'swarm-run = "swarm.cli:cmd_run"' in pyproject

    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
    r = subprocess.run([sys.executable, str(repo / "swarm"), "--help"], env={**env, "SWARM_UV_RUN": "1"}, capture_output=True, text=True)
    assert r.returncode == 0 and "usage: swarm" in r.stdout, r.stderr
    old = subprocess.run(["python3", "-c", "import sys; sys.exit(sys.version_info < (3, 12))"], env=env).returncode
    if not old:                                    # the plain python3 fallback needs what pyproject.toml asks for
        r = subprocess.run([str(repo / "swarm"), "--help"], env=env, capture_output=True, text=True, cwd=repo)
        assert r.returncode == 0 and "usage: swarm" in r.stdout, r.stderr

    if shutil.which("uv"):
        uenv = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(tmp_path / "venv"),
                "SWARM_ROOT": str(st.root), "SWARM_ROUTING": str(st.routing)}
        r = subprocess.run(["uv", "run", "swarm", "--help"], cwd=repo, env=uenv, capture_output=True, text=True)
        assert r.returncode == 0 and "usage: swarm" in r.stdout, r.stderr
        r = subprocess.run(["uv", "run", "python", "-c", "import sys; sys.path.insert(0, 'src'); from swarm.app import runner; assert callable(runner().main)"], cwd=repo, env=uenv, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_tick_land_skip_by_land_ready_age(tmp_path, monkeypatch):
    import argparse, importlib.machinery, importlib.util, os, pathlib, time
    repo = pathlib.Path(__file__).resolve().parents[1]

    def run_tick(age_s):
        ld = importlib.machinery.SourceFileLoader("swarm_tick_mod", str(repo / "src/swarm/cli.py"))
        sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_tick_mod", ld))
        ld.exec_module(sw)
        sw.ROOT = tmp_path
        calls = []
        sw.load = lambda: {"tick": {}, "lanes": {}}
        sw.cmd_land = lambda a: calls.append("land")
        sw.cmd_nudge = lambda a: calls.append("nudge")
        sw.cmd_status = lambda a: None
        monkeypatch.setattr(sw.nudge, "CRSS", "sh")   # a session command that exists
        monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: None)
        f = tmp_path / "LAND_READY.tsv"
        if age_s is not None:
            f.write_text("")
            os_age = time.time() - age_s
            os.utime(f, (os_age, os_age))
        elif f.exists():
            f.unlink()
        sw.cmd_tick(argparse.Namespace())
        return calls

    assert run_tick(None) == ["land", "nudge"], "missing LAND_READY must scan"
    assert run_tick(60) == ["nudge"], "a fresh LAND_READY from the land timer must not be scanned again"
    assert run_tick(3000) == ["land", "nudge"], "a stale LAND_READY must scan"


GAP = 7200   # schedule.restart_min_gap_s in these tests


def _load_swarm_cli(tmp_path, monkeypatch, live=(), mailboxes=("alice", "desk-b")):
    import importlib.machinery, importlib.util, json, os, pathlib
    from swarm.core import notify as recipient
    repo = pathlib.Path(__file__).resolve().parents[1]
    ld = importlib.machinery.SourceFileLoader("swarm_ondone_cli_mod", str(repo / "src/swarm/cli.py"))
    sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_ondone_cli_mod", ld))
    ld.exec_module(sw)
    for d in ("queue", "taken", "done", "queue-parked"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    reg = tmp_path / "owners.json"
    reg.write_text(json.dumps({"mailboxes": [{"mailbox": m} for m in mailboxes]}))
    monkeypatch.setattr(recipient, "REGISTRY", reg)
    monkeypatch.setattr(recipient, "_cache", (None, None))
    monkeypatch.setattr(recipient, "live_sessions", lambda ttl=30: frozenset(live))
    sw.ROOT = tmp_path
    r = json.loads(pathlib.Path(os.environ["SWARM_ROUTING"]).read_text())
    r["schedule"]["restart_min_gap_s"] = GAP
    (tmp_path / "gap.json").write_text(json.dumps(r))
    monkeypatch.setenv("SWARM_ROUTING", str(tmp_path / "gap.json"))
    monkeypatch.setenv("SWARM_RESTART_FOREGROUND", "1")
    monkeypatch.delenv("SWARM_RESTART_BG", raising=False)
    return sw


def test_on_done_rejects_unresolvable_asker(tmp_path, monkeypatch, capsys):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch, live=("desk-a",))
    (tmp_path / "queue" / "j1.md").write_text("cwd: /tmp\nlane: free\nDo work\n")
    monkeypatch.setenv("CRSS_SESSION", "ghost-session")
    monkeypatch.delenv("TMUX", raising=False)

    with pytest.raises(SystemExit) as e:
        sw.cmd_wait(argparse.Namespace(ids=["j1"], timeout=None, on_done=True))
    assert e.value.code not in (0, None)
    assert "cannot be resolved" in str(e.value.code)
    out = capsys.readouterr()
    assert "done_push will wake you" not in out.out
    assert "by:" not in (tmp_path / "queue" / "j1.md").read_text()


def test_on_done_accepts_live_crss_session_without_mailbox(tmp_path, monkeypatch, capsys):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch, live=("desk-a",))
    (tmp_path / "queue" / "j1.md").write_text("cwd: /tmp\nlane: free\nDo work\n")
    monkeypatch.setenv("CRSS_SESSION", "mux_desk-a")
    monkeypatch.delenv("TMUX", raising=False)

    handle = sw.cmd_wait(argparse.Namespace(ids=["j1"], timeout=None, on_done=True))
    assert handle == "on-done j1"
    out = capsys.readouterr().out
    assert "done_push will wake you" in out
    assert "by:" not in (tmp_path / "queue" / "j1.md").read_text() and "mux_desk-a" in (tmp_path / "ONDONE.json").read_text()

    # Bare session name matches an existing by: run:mux_<same> header
    (tmp_path / "queue" / "j2.md").write_text("cwd: /tmp\nlane: free\nby: run:mux_desk-a\nDo work\n")
    monkeypatch.setenv("CRSS_SESSION", "desk-a")
    assert sw.cmd_wait(argparse.Namespace(ids=["j2"], timeout=None, on_done=True)) == "on-done j2"


def test_drop_as_superseded_must_name_work_that_exists(tmp_path, monkeypatch):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "queue" / "sw-4.md").write_text("cwd: /tmp\nlane: any\nDo it.\n")
    (tmp_path / "STATUS.tsv").write_text("00:02Z\tfree\tsw-2\tfail rc=1\t-\t3s\t-\n")
    for target in ("sw-2", "no-such", "sw-4"):   # failed, unknown, itself: none carries the work
        with pytest.raises(SystemExit) as e:
            sw.cmd_drop(argparse.Namespace(id="sw-4", why=f"superseded-by:{target}"))
        assert "names no live or finished" in str(e.value)
    assert (tmp_path / "queue" / "sw-4.md").exists()


def test_restart_defers_within_min_gap_and_drains_on_plain_restart(tmp_path, monkeypatch, capsys):
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))

    # Within the gap without --now: schedules deferred restart via systemd-run, does not restart service yet
    monkeypatch.setattr(sw, "service_age", lambda: 60)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert any(c[0] == "systemd-run" for c in calls) and not any(c[:3] == ["systemctl", "--user", "restart"] for c in calls)

    # Past the gap: plain restart drains first, then restarts service and clears non-manual DRAIN
    calls.clear(); drained = []
    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    monkeypatch.setattr(sw, "drain_wait", lambda: drained.append(True) or True)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert drained == [True]
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)


def test_plain_restart_drain_holds_new_host_starts_and_clears_its_drain(tmp_path, monkeypatch, capsys):
    """A plain restart drains with DRAIN restart so no new host job starts and is cut young; a deferred one writes no DRAIN yet."""
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls, seen = [], []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sw, "service_age", lambda: 60)
    (tmp_path / "DRAIN").unlink(missing_ok=True)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert not (tmp_path / "DRAIN").exists(), "a restart deferred by the gap does not hold starts yet"

    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    def drain():
        seen.append((tmp_path / "DRAIN").read_text() if (tmp_path / "DRAIN").exists() else "")
        return True
    monkeypatch.setattr(sw, "drain_wait", drain)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert seen == ["restart\n"], seen
    assert not (tmp_path / "DRAIN").exists(), "the restart's own drain is cleared once it lands"
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)


def test_plain_restart_returns_and_waits_in_the_background(tmp_path, monkeypatch, capsys):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    monkeypatch.delenv("SWARM_RESTART_FOREGROUND", raising=False)
    spawned = []
    class Child:
        pid = 4242
    monkeypatch.setattr(sw.subprocess, "Popen", lambda argv, **kw: spawned.append((argv, kw)) or Child())
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("foreground must not wait or restart")))
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert "waiting in the background" in capsys.readouterr().out
    assert spawned and spawned[0][0][-1] == "restart"
    assert spawned[0][1]["env"]["SWARM_RESTART_BG"] == "1" and spawned[0][1]["start_new_session"] is True
    assert "4242" in (tmp_path / ".restart_pending").read_text()


def test_a_long_job_cannot_hold_dispatch_past_one_drain_limit(tmp_path, monkeypatch, capsys):
    """At the drain limit with jobs still running the restart lands with WIP save; DRAIN is not kept for an hour."""
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    monkeypatch.setattr(sw, "drain_wait", lambda: False)
    (tmp_path / "taken" / "still-running.md").write_text("cwd: /tmp\nlane: any\nwork\n")
    (tmp_path / "DRAIN").write_text("restart\n")
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls), calls
    assert not any(c[0] == "systemd-run" for c in calls), calls
    assert not (tmp_path / "DRAIN").exists(), "restart's own DRAIN is cleared once the restart lands, never kept past the limit"
    out = capsys.readouterr().out
    assert "past the drain limit" in out and "WIP saved" in out

    # Jobs that finish within the limit still drain quietly first
    calls.clear()
    monkeypatch.setattr(sw, "drain_wait", lambda: True)
    (tmp_path / "DRAIN").write_text("restart\n")
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)
    assert not (tmp_path / "DRAIN").exists()


def test_deferred_restart_runs_in_the_foreground(tmp_path, monkeypatch, capsys):
    """The transient unit's KillMode=control-group kills a background waiter when swarm restart exits, so the unit's restart must stay in the foreground."""
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sw, "service_age", lambda: 60)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    cmd = next(c for c in calls if c[0] == "systemd-run")
    assert "--setenv=SWARM_RESTART_FOREGROUND=1" in cmd, cmd


def test_a_deferred_restart_retries_under_a_second_unit_name(tmp_path, monkeypatch, capsys):
    """The deferred restart runs inside swarm-restart-later.service, so systemd refuses that name for its retry (26 Dec: DRAIN stayed on)."""
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    units, busy = [], {"swarm-restart-later"}
    real_time = _time.time
    def run(cmd, **kw):
        if cmd[0] != "systemd-run": return subprocess.CompletedProcess(cmd, 0, "", "")
        unit = next(c for c in cmd if c.startswith("--unit=")).removeprefix("--unit=")
        if unit in busy: return subprocess.CompletedProcess(cmd, 1, "", f"Unit {unit}.service was already loaded or has a fragment file.")
        units.append(unit)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", run)
    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    monkeypatch.setattr(sw, "drain_wait", lambda: False)
    (tmp_path / "DRAIN").write_text("manual\n")   # an operator's manual drain still defers: never lifted, never forced past it
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert units == ["swarm-restart-retry"] and "not scheduled" not in capsys.readouterr().out
    busy.add("swarm-restart-retry")   # neither name free: say so
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert "retry not scheduled" in capsys.readouterr().out


def test_restart_now_overtakes_a_waiting_restart_which_stands_down(tmp_path, monkeypatch, capsys):
    import argparse, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "active", ""))
    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    restarted = lambda: sum(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)
    (tmp_path / "taken" / "long.md").write_text("cwd: /tmp\nlane: any\nwork\n")
    (tmp_path / ".restart_pending").write_text("")   # a plain restart is waiting for long.md
    (tmp_path / "DRAIN").write_text("restart\n")
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert restarted() == 0 and "already pending" in capsys.readouterr().out
    sw.cmd_restart(argparse.Namespace(now=True, no_restart=False))
    assert restarted() == 1 and not (tmp_path / "DRAIN").exists()

    # the waiting restart: --now is coming, is done, or DRAIN was lifted. No second restart, no retry, no new DRAIN
    def now_coming(): (tmp_path / ".restart_pending").write_text("now")
    def now_done(): (tmp_path / ".restart_pending").unlink(missing_ok=True)
    for overtake in (now_coming, now_done, lambda: (tmp_path / ".restart_pending").unlink(missing_ok=True)):
        for drained in (True, False):
            calls.clear(); (tmp_path / ".restart_pending").unlink(missing_ok=True); (tmp_path / "DRAIN").unlink(missing_ok=True)
            monkeypatch.setattr(sw, "drain_wait", lambda: overtake() or drained)
            sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
            assert restarted() == 0 and not any(c[0] == "systemd-run" for c in calls) and "standing down" in capsys.readouterr().out
            assert (tmp_path / ".restart_pending").exists() == (overtake is now_coming), "--now keeps its own pending file"


def test_a_restart_waits_only_for_jobs_it_would_cut_off(tmp_path, monkeypatch):
    """Only a recorded box job the next runner adopts is skipped; a job from before the drain without a record (devin box, group, or still setting up) holds the restart up, and one that started during the drain does not."""
    import json, os, time as _time, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    now = _time.time(); live = tmp_path / "live"; live.mkdir()
    monkeypatch.setattr(sw, "runner", lambda: types.SimpleNamespace(box_record=lambda t: (live / f"{t}.box.json").exists()))
    (tmp_path / "DRAIN").write_text("restart\n"); os.utime(tmp_path / "DRAIN", (now - 600,) * 2); (tmp_path / ".restart_pending").write_text("")
    def job(tid, start, box=False):
        (tmp_path / "taken" / f"{tid}.md").write_text("cwd: /tmp\nlane: any\nwork\n")
        if start: (live / f"{tid}.start").write_text(f"{start}\n")
        if box: (live / f"{tid}.box.json").write_text(json.dumps({}))
    job("box-old", now - 3000, box=True); job("box-setup", now - 900); job("box-new", now - 60)
    assert sw.restart_waits(sw.drain_since()) == ["box-setup"] and sw.drain_wait(5) is False
    (live / "box-setup.box.json").write_text(json.dumps({}))   # setup finished: adopted on restart now
    assert sw.restart_waits(sw.drain_since()) == [] and sw.drain_wait(5) is True
    job("host-old", now - 3000); job("host-edge", now - 605); job("unknown", None)
    assert sorted(sw.restart_waits(sw.drain_since())) == ["host-edge", "host-old", "unknown"]
    monkeypatch.setattr(sw, "drain_limit", lambda: 0)
    assert sw.drain_wait() is False


def test_restart_flag_dead_pid_live_pid_and_expiry(tmp_path, monkeypatch, capsys):
    """A killed restart leaves the flag: a dead pid or a passed expiry lets a later restart take over; a live one still dedupes."""
    import argparse, os, subprocess, time as _time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    real_time = _time.time
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    monkeypatch.setattr(sw.time, "time", lambda: real_time() + 60)
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sw, "service_age", lambda: GAP + 60)
    monkeypatch.setattr(sw, "drain_wait", lambda: True)
    restarted = lambda: sum(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)
    pend = tmp_path / ".restart_pending"
    dead = 999999
    while os.path.exists(f"/proc/{dead}"): dead += 1

    def take(pid, expiry):
        calls.clear(); pend.write_text(f"\n{pid} {expiry}\n"); os.utime(pend, (real_time(), real_time()))
        sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))

    take(dead, int(real_time() + 3600))   # dead pid: the later restart takes over
    assert restarted() == 1 and "already pending" not in capsys.readouterr().out
    take(os.getpid(), int(real_time() - 100))   # expired: takeover even though the pid lives
    assert restarted() == 1 and "already pending" not in capsys.readouterr().out
    take(os.getpid(), int(real_time() + 3600))   # live pid, unexpired: dedupe, no second restart
    assert restarted() == 0 and "already pending" in capsys.readouterr().out


def test_readers_ignore_a_dead_pending_flag(tmp_path):
    """runner draining() lifts a restart drain whose waiting process died; ops_loop's tick ignores the flag too."""
    import os, time as _time
    from swarm.core import claim
    dead = 999999
    while os.path.exists(f"/proc/{dead}"): dead += 1
    (tmp_path / "DRAIN").write_text("restart\n")
    (tmp_path / ".restart_pending").write_text(f"\n{dead} {int(_time.time() + 3600)}\n")
    assert claim.draining(root=str(tmp_path)) == "", "a dead pending restart no longer guards the drain"
    (tmp_path / ".restart_pending").write_text("")   # pid-less keeps the old mtime freshness
    assert claim.draining(root=str(tmp_path)) == "restart"


def test_job_show_shows_skip_reason(tmp_path, monkeypatch, capsys):
    import argparse, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "done" / "rv-a-1.md").write_text("cwd: /tmp\nlane: any\nReview.\n")
    (tmp_path / "STATUS.tsv").write_text("12:00Z\t-\trv-a-1\tskipped\treview verdict already exists\t2026-12-24T12:00Z\n")
    monkeypatch.setattr(sw, "runner", lambda: types.SimpleNamespace(queued_block=lambda qp, root: ""))
    sw.cmd_show(argparse.Namespace(id="rv-a-1"))
    out = capsys.readouterr().out
    assert "skipped: review verdict already exists" in out, out


def test_job_ops_bump_edit_show_peek_send_and_ls(tmp_path, monkeypatch, capsys):
    import argparse, json
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "out").mkdir(exist_ok=True)
    repo = tmp_path / "repo"; repo.mkdir()
    qf = tmp_path / "queue" / "j-ops.md"
    qf.write_text(f"cwd: {repo}\nlane: any\nFix bug.\n")
    (tmp_path / "out" / "j-ops.free.log").write_text("line1\nline2\n")
    monkeypatch.setattr(sw, "problems", lambda text, tid=None: [])
    monkeypatch.setenv("EDITOR", "true")

    sw.cmd_bump(argparse.Namespace(id="j-ops", n=9))
    assert "pri: 9" in qf.read_text()

    sw.cmd_edit(argparse.Namespace(id="j-ops"))
    assert "lint ok" in capsys.readouterr().out

    sw.cmd_peek(argparse.Namespace(id="j-ops", lines=5))
    assert "line2" in capsys.readouterr().out

    import types
    monkeypatch.setattr(sw, "runner", lambda: types.SimpleNamespace(queued_block=lambda qp, root: ""))
    sw.cmd_show(argparse.Namespace(id="j-ops"))
    assert "state: queued" in capsys.readouterr().out

    sw.cmd_ls(argparse.Namespace(json=True))
    listed = json.loads(capsys.readouterr().out)
    assert any(e["id"] == "j-ops" and e["state"] == "queued" for e in listed)

    with pytest.raises(SystemExit) as e:
        sw.cmd_send(argparse.Namespace(id="j-ops", text=["hello"]))
    assert "batch job" in str(e.value)


def test_feedback_list_lists_rows_and_never_files_list(tmp_path, monkeypatch, capsys):
    import argparse, pathlib
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    fb = pathlib.Path(tmp_path) / "FEEDBACK.tsv"
    sw.cmd_feedback(argparse.Namespace(text=["list"], kind="papercut", from_name=None, sha=None, stale_reason=None))
    assert "open 0, dropped 0" in capsys.readouterr().out and not fb.exists()
    fb.write_text("38b62b\t2026-12-24T23:43Z\tagents\tpapercut\tnew\t\t\t1\tlist\n")
    sw.cmd_feedback(argparse.Namespace(text=["list"], kind="papercut", from_name=None, sha=None, stale_reason=None))
    out = capsys.readouterr().out
    assert "38b62b" in out and "open 1, dropped 0" in out and fb.read_text().count("\n") == 1
    sw.cmd_feedback(argparse.Namespace(text=["still a bug"], kind="bug", from_name=None, sha=None, stale_reason=None))
    assert "filed" in capsys.readouterr().out and fb.read_text().count("\n") == 2


def test_feedback_show_prints_a_row_and_a_lone_word_is_not_filed(tmp_path, monkeypatch, capsys):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    f = tmp_path / "FEEDBACK.tsv"
    f.write_text("38b62b\t2026-12-24T23:43Z\tagents\tpapercut\tnew\t\t\t1\t" + "a long note " * 20 + "\n")
    before = f.read_text()
    def run(*text):
        with pytest.raises(SystemExit) as e: sw.cmd_feedback(argparse.Namespace(text=list(text), kind="papercut", from_name=None, sha=None, stale_reason=None))
        return e.value.code, capsys.readouterr().out
    code, out = run("show", "fb-38b62b"); assert code == 0 and out.count("a long note") == 20
    assert run("show", "ffffff")[0] == 1 and "nothing filed" in run("lst")[0]
    sw.cmd_feedback(argparse.Namespace(text=["ls"], kind="papercut", from_name=None, sha=None, stale_reason=None))
    assert "open 1, dropped 0" in capsys.readouterr().out and f.read_text() == before


def test_feedback_list_shows_rows_landed_in_the_last_seven_days(tmp_path, monkeypatch, capsys):
    import argparse, time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    f = tmp_path / "FEEDBACK.tsv"
    old = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 9 * 86400))
    now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    f.write_text(f"aa11bb\t{old}\talice\tbug\tlanded\t\t{old}\t1\told one\t\t\n"
                 f"cc22dd\t{now}\tbob\tbug\tlanded\t\t{now}\t1\tnew one\t\tde3456\n")
    ns = lambda from_name=None: argparse.Namespace(text=[], kind="bug", from_name=from_name, sha=None, stale_reason=None)
    sw.cmd_feedback(ns())
    out = capsys.readouterr().out
    assert "fb-cc22dd" in out and "bob" in out and "de3456" in out and "fb-aa11bb" not in out
    sw.cmd_feedback(ns("bob"))
    assert "fb-cc22dd" in capsys.readouterr().out
    sw.cmd_feedback(ns("alice"))
    assert "fb-cc22dd" not in capsys.readouterr().out


def test_spawn_alias_queues_from_file_stdin_and_is_idempotent(tmp_path, monkeypatch, capsys):
    import argparse, io, json
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(sw, "problems", lambda text, tid=None: [])
    repo = tmp_path / "repo"; repo.mkdir()
    brief = f"cwd: {repo}\nlane: any\ncheck: true\nDo the thing.\n"
    brief2 = f"cwd: {repo}\nlane: any\ncheck: true\nDo another thing.\n"
    f = tmp_path / "brief.md"; f.write_text(brief)
    ns = lambda **kw: argparse.Namespace(**{**dict(name="j-spawn", file=str(f), repo=None, task=None, lane="any",
                                                   where=None, run=None, model=None, id=None, by=None, replace=None, json=False), **kw})
    sw.cmd_spawn(ns())
    assert (tmp_path / "queue" / "j-spawn.md").exists()
    q = (tmp_path / "queue" / "j-spawn.md").read_text()
    assert q.startswith(f"cwd: {repo}\n") and "Do the thing." in q

    sw.cmd_spawn(ns())
    assert "j-spawn state: queued" in capsys.readouterr().out

    monkeypatch.setattr(sw.sys, "stdin", io.StringIO(brief2))
    sw.cmd_spawn(ns(name="j-stdin", file="-"))
    assert (tmp_path / "queue" / "j-stdin.md").exists()
    capsys.readouterr()

    sw.cmd_spawn(ns(json=True))
    assert json.loads(capsys.readouterr().out) == {"name": "j-spawn", "id": "j-spawn", "state": "queued"}

    with pytest.raises(SystemExit) as e:
        sw.cmd_spawn(ns(name="bad id", file=str(f)))
    assert e.value.code == 2


def test_reap_alias_closes_like_drop_and_bad_usage_exits_2(swarm_stack, tmp_path):
    import os, pathlib, subprocess, sys
    st = swarm_stack({"free": lane()})
    repo = tmp_path / "repo"; repo.mkdir()
    (st.root / "queue" / "b1.md").write_text(f"cwd: {repo}\nlane: free\nFix it.\n")
    swarm = str(pathlib.Path(__file__).resolve().parents[1] / "swarm")
    env = {**os.environ, "SWARM_COPY_ACTS": "1"}
    bad = subprocess.run([sys.executable, swarm, "reap", "b1", "--why", "operator"], capture_output=True, text=True, env=env)
    assert bad.returncode == 2 and (st.root / "queue" / "b1.md").exists()
    ok = subprocess.run([sys.executable, swarm, "reap", "b1", "--why", "operator: duplicate", "--json"], capture_output=True, text=True, env=env)
    assert ok.returncode == 0, ok.stderr
    import json
    assert json.loads(ok.stdout)["state"] == "dropped" and (st.root / "done" / "b1.md").exists()


def test_section5_json_and_usage_exit_codes(tmp_path, monkeypatch, capsys):
    import argparse, json, types
    from swarm.addons import views
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    sw.cmd_notify(argparse.Namespace(action="ls", prefix="", to=None, sender=None, json=True))
    assert json.loads(capsys.readouterr().out) == {"watches": []}
    sw.cmd_notify(argparse.Namespace(action="add", prefix="rv-", to="desk", sender="swarm", json=True))
    assert json.loads(capsys.readouterr().out)["state"] == "watching"
    with pytest.raises(SystemExit) as e:
        sw.cmd_notify(argparse.Namespace(action="rm", prefix="missing", to=None, sender=None, json=True))
    assert e.value.code == 2

    monkeypatch.setattr(sw, "_ops", lambda: types.SimpleNamespace(tidy=lambda st, dry: "nothing to tidy"))
    sw.cmd_tidy(argparse.Namespace(dry_run=True, json=True))
    assert json.loads(capsys.readouterr().out)["summary"] == "nothing to tidy"

    tm = types.SimpleNamespace(ROOT=tmp_path, query=lambda sql, args=(): (["job", "cause"], [("j1", "timeout")]))
    views.fails_view(tm, tmp_path, None, None, 10, as_json=True)
    assert json.loads(capsys.readouterr().out) == [{"job": "j1", "cause": "timeout"}]
    views.sql_view(tm, "sql", "select 1", as_json=True)
    assert json.loads(capsys.readouterr().out) == [{"job": "j1", "cause": "timeout"}]

    with pytest.raises(SystemExit) as e:
        sw.cmd_caps(argparse.Namespace(pairs=["nope"], json=True))
    assert e.value.code == 2 and "bad pair" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        sw.cmd_model(argparse.Namespace(pair="nope=x", json=True))
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        sw.cmd_doctor(argparse.Namespace(lanes=["ghost"], json=True))
    assert e.value.code == 2


def test_per_job_status_wait_and_send_cover_their_paths(tmp_path, monkeypatch, capsys):
    import argparse, subprocess, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "STATUS.tsv").write_text("12:00Z\tfree\tj-1\tok\t-\t2s\t-\n")
    (tmp_path / "queue" / "j-w.md").write_text("cwd: /tmp\nlane: free\nWait.\n")
    (tmp_path / "queue" / "j-s.md").write_text("cwd: /tmp\nlane: free\nsession: desk\nTalk.\n")
    monkeypatch.setattr(sw, "_ready", types.SimpleNamespace(verdict=lambda kind, tid: "ok" if kind == "rv" else ""))
    sw.cmd_status(argparse.Namespace(ids=["j-1"], json=False, all=False))
    out = capsys.readouterr().out
    assert "j-1" in out and "rv=ok" in out and "rv2=" in out
    sw.cmd_status(argparse.Namespace(ids=["missing-job"], json=False, all=False))
    assert "missing-job: " in capsys.readouterr().out
    seen = []
    monkeypatch.setattr(sw, "recipient", types.SimpleNamespace(wait_jobs=lambda root, ids, **kw: seen.append((root, ids, kw))))
    sw.cmd_wait(argparse.Namespace(ids=["j-w"], timeout=5, json=False, on_done=False))
    assert seen and seen[0][1] == ["j-w"] and seen[0][2]["timeout"] == 5
    with pytest.raises(SystemExit) as e:
        sw.cmd_wait(argparse.Namespace(ids=["nope"], timeout=None, on_done=False))
    assert "no job" in str(e.value)
    sent = []
    monkeypatch.setattr(sw, "recipient", types.SimpleNamespace(run_notice=lambda cmd, strict=False: sent.append(cmd) or subprocess.CompletedProcess(cmd, 0)))
    monkeypatch.setattr(sw, "CRSS", "crss")
    with pytest.raises(SystemExit) as e:
        sw.cmd_send(argparse.Namespace(id="j-s", text=["hello"]))
    assert e.value.code == 0 and sent == [["crss", "send", "desk", "hello"]]


def test_flag_drain_and_resume_and_meter_wiring(tmp_path, monkeypatch, capsys):
    import argparse, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    sw.cmd_flag(argparse.Namespace(cmd="drain"))
    assert (tmp_path / "DRAIN").read_text() == "manual\n" and "drain on" in capsys.readouterr().out
    sw.cmd_flag(argparse.Namespace(cmd="resume"))
    assert not (tmp_path / "DRAIN").exists() and "drain off" in capsys.readouterr().out
    calls = []
    monkeypatch.setattr(sw, "load", lambda: {"lanes": {}})
    monkeypatch.setattr(sw, "probe", types.SimpleNamespace(operator_meter=lambda root, conf, lane, action: calls.append((root, lane, action)) or f"{lane} {action}"))
    sw.cmd_meter(argparse.Namespace(lane="devin", action="used=42"))
    assert calls == [(tmp_path, "devin", "used=42")] and "devin used=42" in capsys.readouterr().out


def test_usage_query_commands_sql_stats_fails_and_ls(tmp_path, monkeypatch, capsys):
    import argparse, json, types
    from swarm.addons import views
    sw = _load_swarm_cli(tmp_path, monkeypatch)

    def query(sql, args=()):
        if "FROM failures" in sql:
            return ["ts", "lane", "job", "submitter", "cause", "blame", "detail", "brief_head"], [
                ("2026-12-24T00:00Z", "fw", "j1", "alice", "timeout", "lane", "slow", "head1")]
        return ["job", "cause"], [("j1", "timeout")]

    tm = types.SimpleNamespace(ROOT=tmp_path, query=query, results=lambda *a, **k: {"rows": [1]}, success_by_day=lambda *a, **k: {"d": 1})
    monkeypatch.setattr(sw, "_telemetry", tm)
    monkeypatch.setattr(views, "hooks_stats", lambda *a, **k: ([], []))

    sw.cmd_sql(argparse.Namespace(query="select 1", json=True))
    assert json.loads(capsys.readouterr().out) == [{"job": "j1", "cause": "timeout"}]

    sw.cmd_stats(argparse.Namespace(window="24h", lane=None, lever=None, merged=False))
    got = json.loads(capsys.readouterr().out)
    assert got["window"] == "24h" and got["rows"] == [{"job": "j1", "cause": "timeout"}] and got["results"] == {"rows": [1]}

    sw.cmd_fails(argparse.Namespace(submitter="alice", cause=None, limit=10, json=True))
    got = json.loads(capsys.readouterr().out)
    assert got and got[0]["job"] == "j1" and got[0]["submitter"] == "alice"


def test_news_prints_newest_entries_and_empty_message(tmp_path, monkeypatch, capsys):
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "SWARM_NEWS.md").write_text("# head\n\n" + "".join(f"e{i} changed\ndo {i}\nwho {i}\n\n" for i in range(12)))
    sw.cmd_news()
    out = capsys.readouterr().out
    assert out.startswith("e0 changed\ndo 0\nwho 0") and "who 9" in out and "e10" not in out and "# head" not in out, out
    (tmp_path / "SWARM_NEWS.md").unlink()
    sw.cmd_news()
    assert "no entries" in capsys.readouterr().out


def test_nudge_maps_a_retired_submitter_to_its_successor(tmp_path, monkeypatch, capsys):
    import argparse, json, types
    from swarm.core import config
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"site": {"retired": {"old-seat": "new-seat"}}}))
    monkeypatch.setattr(config, "PATH", routing)
    monkeypatch.setattr(sw, "nudge", types.SimpleNamespace(CRSS="crss"))

    def nudge_to(recorded):
        monkeypatch.setattr(sw, "recipient", types.SimpleNamespace(run_notice=lambda *a, **k: types.SimpleNamespace(returncode=0), submitter_of=lambda tid, base, text: recorded, brief_text_of=lambda tid: ""))
        sw.cmd_nudge(argparse.Namespace(id="j1", text=["hi"], json=True))
        return json.loads(capsys.readouterr().out)["to"]

    assert nudge_to("old-seat") == "new-seat"
    assert nudge_to("live-seat") == "live-seat"


def test_doctor_runs_the_lane_tool_in_the_empty_doctor_folder(tmp_path, monkeypatch, capsys):
    import argparse, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(sw, "load", lambda: {"lanes": {"a": {"tool": "opencode", "model": "m/x", "cap": 1}}})
    seen = []
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: seen.append(kw.get("cwd")) or types.SimpleNamespace(stdout="OK\n", stderr="", returncode=0))
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    sw.cmd_doctor(argparse.Namespace(lanes=["a"]))
    assert seen == [str(sw._config.site_path("doctor_cache"))]


def test_doctor_unprefixed_model_lane_runs_and_bad_lane_does_not_stop_the_next(tmp_path, monkeypatch, capsys):
    import argparse, json, types
    from swarm.core import pools
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(pools, "_run", types.SimpleNamespace(zdr_lane=lambda L: False, zdr_headers=lambda L: {}))
    L = {"tool": "opencode", "model": "deepseek-v4.1-flash-1214", "base_url": "http://127.0.0.1:9/v1", "key": "/tmp/k", "cap": 1}
    assert "deepseek-v4.1-flash-1214" in pools.pool_config(L)["provider"]["deepseek-v4.1-flash-1214"]["models"]
    lanes = {"unprefixed": L,
             "nokey": {"tool": "opencode", "model": "m/x", "cap": 1, "key": str(tmp_path / "nokey")},
             "good": {"tool": "opencode", "model": "m/x", "cap": 1}}
    monkeypatch.setattr(sw, "load", lambda: {"lanes": lanes})

    def pool_env(v):
        if v.get("model") == "m/x" and "key" in v: raise FileNotFoundError(str(tmp_path / "nokey"))
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(pools.pool_config(v))}

    monkeypatch.setattr(sw, "runner", lambda: types.SimpleNamespace(pool_env=pool_env))
    ran = []
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: ran.append(cmd) or types.SimpleNamespace(stdout="OK\n", stderr="", returncode=0))
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit) as e: sw.cmd_doctor(argparse.Namespace(lanes=["unprefixed", "nokey", "good"]))
    assert e.value.code == 1
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3 and out[0].startswith("unprefixed") and " ok" in out[0]
    assert out[1].startswith("nokey") and "FAIL" in out[1] and "FileNotFoundError" in out[1]
    assert out[2].startswith("good") and " ok" in out[2]
    assert len(ran) == 2


def test_doctor_reports_a_held_lane_at_once_with_the_reset_time(swarm_stack, capsys, monkeypatch):
    import argparse, json, time
    st = swarm_stack({"free": lane(tool="opencode", model="x/y", gateway="zen-free", cap=1, cost="free")})
    sw = st.load("swarm.cli"); sw.ROOT = st.root
    until = time.time() + 3600
    (st.root / "pauses.json").write_text(json.dumps({"holds": {"free": until}, "causes": {"free": "free-limit"}}))
    called = []
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: called.append(a) or (_ for _ in ()).throw(AssertionError("ran a held lane")))
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit) as e: sw.cmd_doctor(argparse.Namespace(lanes=["free"], json=False))
    assert e.value.code == 1 and called == []
    out = capsys.readouterr().out
    when = time.strftime("%m-%d %H:%MZ", time.gmtime(until))
    assert f"held free-limit until {when}" in out, out
    with pytest.raises(SystemExit): sw.cmd_doctor(argparse.Namespace(lanes=["free"], json=True))
    got = json.loads(capsys.readouterr().out)["lanes"][0]
    assert not got["ok"] and got["output"] == f"held free-limit until {when}" and called == []


def test_doctor_keeps_partial_output_when_the_lane_call_times_out(swarm_stack, capsys, monkeypatch):
    import argparse, subprocess
    st = swarm_stack({"free": lane(tool="opencode", model="x/y", gateway="zen-free", cap=1, cost="free")})
    sw = st.load("swarm.cli"); sw.ROOT = st.root
    def boom(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 120, output="HTTP 429 Too Many Requests\n", stderr="Free usage limit reached. Reset at 02:00 UTC.\n")
    monkeypatch.setattr(sw.subprocess, "run", boom)
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit): sw.cmd_doctor(argparse.Namespace(lanes=["free"], json=False))
    out = capsys.readouterr().out
    assert "timeout 120 s" in out and "429" in out and "Reset at 02:00 UTC" in out, out

def _held_stack(swarm_stack, lanes):
    st = swarm_stack(lanes)
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    (st.root / "queue" / "t-fail-retry.md").write_text(f"cwd: {st.root}\nlane: any\nFix it.\n")
    return st, sw


def _three_views(sw, capsys):
    import argparse
    ns = lambda ids: argparse.Namespace(ids=ids, json=False, all=False)
    sw.cmd_status(ns(["t-fail-retry"])); one = capsys.readouterr().out
    sw.cmd_show(argparse.Namespace(id="t-fail-retry")); show = capsys.readouterr().out
    return one, show


def test_drain_is_named_as_the_hold_and_no_eta_is_given(swarm_stack, capsys, monkeypatch):
    import argparse
    st, sw = _held_stack(swarm_stack, {"free": lane()})
    (st.root / "DRAIN").write_text("manual\n")
    for out in _three_views(sw, capsys):
        assert "held: drain on (swarm resume)" in out and "ETA" not in out, out
    monkeypatch.setattr(sw, "sh", lambda *a: "")
    sw.cmd_status(argparse.Namespace(ids=[], json=False, all=False))
    assert "held: drain on (swarm resume)" in capsys.readouterr().out


def test_a_waiting_restart_is_not_called_a_manual_drain(swarm_stack, capsys):
    import os
    st, sw = _held_stack(swarm_stack, {"free": lane()})
    (st.root / ".restart_pending").write_text(f"{os.getpid()} {int(__import__('time').time() + 1800)}\n")   # a plain restart waits quietly: no DRAIN, no hold
    for out in _three_views(sw, capsys):
        assert "held:" not in out and "swarm resume" not in out, out


def test_status_names_a_restart_waiting_quietly(swarm_stack, capsys, monkeypatch):
    import argparse, os, time as _time
    st, sw = _held_stack(swarm_stack, {"free": lane()})
    (st.root / ".restart_pending").write_text(f"{os.getpid()} {int(_time.time() + 1800)}\n")
    (st.root / "taken" / "long.md").write_text("cwd: /tmp\nlane: any\nwork\n")
    (st.root / "live").mkdir(exist_ok=True); (st.root / "live" / "long.start").write_text(f"{_time.time() - 600}\n")
    monkeypatch.setattr(sw, "sh", lambda *a: "")
    sw.cmd_status(argparse.Namespace(ids=[], json=False, all=False))
    out = capsys.readouterr().out
    assert "a restart is waiting quietly: 1 running job(s) it would cut off" in out, out


def test_a_job_every_lane_already_tried_says_so(swarm_stack, capsys):
    st, sw = _held_stack(swarm_stack, {"free": lane()})
    (st.root / "STATUS.tsv").write_text("12:00Z\tfree\tt-fail\tfail rc=1\t-\t90s\t-\n")
    for out in _three_views(sw, capsys):
        assert "held: every lane already tried it" in out and "ETA" not in out, out

def test_a_check_failed_retry_is_not_held_as_every_lane_tried(swarm_stack, capsys):
    st, sw = _held_stack(swarm_stack, {"free": lane()})
    (st.root / "STATUS.tsv").write_text("12:00Z\tfree\tt-fail\tfail check_failed\t-\t90s\t-\n")
    for out in _three_views(sw, capsys):
        assert "held: every lane already tried it" not in out, out


def test_model_sets_any_known_lane(swarm_stack, capsys):
    import argparse, json
    st = swarm_stack({"free": lane(), "pick": lane(tool="claude", model="h-old", trailer_by_model={"h-old": "1"})})
    sw = st.load("swarm.cli")
    sw.ROUTING = st.routing
    sw.cmd_model(argparse.Namespace(pair="free=fake/m2"))
    assert json.loads(st.routing.read_text())["lanes"]["free"]["model"] == "fake/m2"
    for pair, says in (("nope=x", "unknown lane"), ("free=", "needs a model"), ("pick=bogus", "h-old")):
        with pytest.raises(SystemExit):
            sw.cmd_model(argparse.Namespace(pair=pair))
        assert says in capsys.readouterr().err, pair


def test_restart_timer_names_follow_the_service_unit(tmp_path, monkeypatch):
    import subprocess
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(sw.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(sw._settings, "get", lambda key, conf=None: "second.service")
    sw.restart_timers_stop()
    assert [c[-1] for c in calls] == ["second-restart-later.timer", "second-restart-retry.timer"]


def test_eta_is_unknown_on_a_small_sample(tmp_path, monkeypatch):
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "queue" / "j-new.md").write_text("cwd: /tmp\nlane: any\nWait.\n")
    monkeypatch.setattr(sw, "median_wait", lambda kind: None)
    monkeypatch.setattr(sw, "drain_rate", lambda: 1.0)   # two jobs in two hours
    assert sw.queue_eta("j-new") == "queue position 1 of 1, ETA unknown (too few finished jobs)"
    monkeypatch.setattr(sw, "drain_rate", lambda: 6.0)
    assert "ETA ~10 min" in sw.queue_eta("j-new")


def test_median_wait_needs_a_sample(tmp_path, monkeypatch):
    import sqlite3, time
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    db = tmp_path / "t.db"
    monkeypatch.setattr(sw, "db_path", lambda root=None: db)
    con = sqlite3.connect(db)
    con.execute("create table jobs (kind text, wait_s int, ended text)")
    row = ("work", 60, time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()))
    con.executemany("insert into jobs values (?,?,?)", [row] * 2); con.commit()
    assert sw.median_wait("work") is None
    con.executemany("insert into jobs values (?,?,?)", [row] * 3); con.commit(); con.close()
    assert sw.median_wait("work") == 60


@pytest.mark.parametrize("editor,says", [("true --wait", "lint ok"), ("no-such-editor", "edit: cannot run"), ("'open", "edit: cannot run")])
def test_edit_takes_an_editor_with_arguments_and_names_a_missing_one(tmp_path, monkeypatch, capsys, editor, says):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "queue" / "j-ed.md").write_text("cwd: /tmp\nlane: any\nFix.\n")
    monkeypatch.setattr(sw, "problems", lambda text, tid=None: [])
    monkeypatch.setenv("EDITOR", editor)
    try:
        sw.cmd_edit(argparse.Namespace(id="j-ed"))
        out = capsys.readouterr().out
    except SystemExit as e:
        out = str(e.code)
    assert says in out, out

def test_edit_lint_failure_leaves_the_queued_brief_unchanged(tmp_path, monkeypatch):
    import argparse, os, stat
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    queued = tmp_path / "queue" / "j-ed.md"
    queued.write_text("cwd: /tmp\nlane: any\nFix.\n")
    editor = tmp_path / "bad-editor.sh"
    editor.write_text('#!/bin/sh\necho broken > "$1"\n')
    editor.chmod(editor.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sw, "problems", lambda text, tid=None: ["bad body"] if "broken" in text else [])
    monkeypatch.setenv("EDITOR", str(editor))
    with pytest.raises(SystemExit):
        sw.cmd_edit(argparse.Namespace(id="j-ed"))
    assert queued.read_text() == "cwd: /tmp\nlane: any\nFix.\n"

def test_edit_does_not_requeue_a_brief_taken_while_the_editor_was_open(tmp_path, monkeypatch):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    queued = tmp_path / "queue" / "j-ed.md"
    queued.write_text("cwd: /tmp\nlane: any\nFix.\n")
    monkeypatch.setattr(sw, "problems", lambda text, tid=None: [])
    monkeypatch.setenv("EDITOR", f"sh -c 'rm {queued}'")
    with pytest.raises(SystemExit, match="left the queue"):
        sw.cmd_edit(argparse.Namespace(id="j-ed"))
    assert not queued.exists()

def test_status_id_json_reports_only_a_real_run_duration(tmp_path, monkeypatch, capsys):
    import argparse, json
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "STATUS.tsv").write_text(
        "2026-12-27T00:00Z\tfree\tj-1\tok\t-\t42s\tj-1.free.log\t2026-12-27T00:01Z\n"
        "2026-12-27T00:00Z\tfree\tj-2\tstopped\trequeued\tsaved: commits=1 age=700s\t2026-12-27T00:01Z\n")
    sw.cmd_status(argparse.Namespace(ids=["j-1", "j-2"], json=True, all=False))
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["j-1"]["run"] == "42s" and rows["j-1"]["log"] == "j-1.free.log"
    assert rows["j-2"]["run"] == "-"


def test_add_names_a_file_it_cannot_read(tmp_path, monkeypatch):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(argparse.Namespace(file=str(tmp_path / "gone.md"), id=None))
    assert str(e.value).startswith("add: cannot read")


def test_add_applies_header_flags_to_a_file_brief(swarm_stack, tmp_path, monkeypatch):
    import sys as _sys
    from conftest import mkrepo
    st = swarm_stack({"free": lane(), "other": lane()})
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "only_installed", lambda *a, **k: None)
    repo = mkrepo(tmp_path / "repo")
    f = tmp_path / "flags.md"
    f.write_text(f"cwd: {repo}\nlane: free\nwhere: sandbox\nEdit a.py and run the narrow test.\n")
    monkeypatch.setattr(_sys, "argv", ["swarm", "add", str(f), "--lane", "other", "--where", "host", "--model", "m/y", "--run", "make check"])
    sw._main()
    head = (st.root / "queue" / "flags.md").read_text()
    for line in ("lane: other", "where: host", "model: m/y", "run: make check"):
        assert line + "\n" in head, head
    assert "where: sandbox" not in head and "lane: free" not in head, head


@pytest.mark.parametrize("brief", ["---\ncwd: {repo}\nlane: free\n---\nEdit a.py and run the narrow test.\n",
                                   "\ufeff\ncwd: {repo}\nlane: free\nEdit a.py and run the narrow test.\n"])
def test_add_header_flags_keep_a_brief_that_is_rewritten_first(swarm_stack, tmp_path, monkeypatch, brief):
    import sys as _sys
    from conftest import mkrepo
    st = swarm_stack({"free": lane(), "other": lane()})
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "only_installed", lambda *a, **k: None)
    repo = mkrepo(tmp_path / "repo")
    f = tmp_path / "front.md"
    f.write_text(brief.format(repo=repo))
    monkeypatch.setattr(_sys, "argv", ["swarm", "add", str(f), "--lane", "other"])
    sw._main()
    head = (st.root / "queue" / "front.md").read_text()
    assert head.startswith(f"cwd: {repo}\nlane: other\n"), head


def test_show_status_json_and_ls_for_scripts(tmp_path, monkeypatch, capsys):
    import argparse, json
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "STATUS.tsv").write_text("12:00Z\tfree\tj-1\tok\t-\t2s\t-\n")
    with pytest.raises(SystemExit) as e:
        sw.cmd_show(argparse.Namespace(id="nosuch"))
    assert e.value.code == "no job nosuch"
    sw.cmd_status(argparse.Namespace(ids=["j-1", "gone"], json=True, all=False))
    rows = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in rows] == ["j-1", "gone"] and rows[0]["status"] == "ok" and rows[1]["note"] == "no STATUS row"
    monkeypatch.setattr(sw.views, "job_list", lambda root: [{"id": "j-1", "lane": "free", "state": "done", "wait": None, "run": None}])
    sw.cmd_ls(argparse.Namespace(json=False))
    assert capsys.readouterr().out.splitlines()[1] == "j-1\tfree\tdone\t-\t-\t-"


def test_fill_and_ab_reject_unknown_names(swarm_stack, monkeypatch, capsys):
    import argparse
    st = swarm_stack({"free": lane()})
    sw, fill = st.load("swarm.cli"), st.load("swarm.fill")
    monkeypatch.setattr(fill, "only_installed", lambda *a: None)
    with pytest.raises(SystemExit) as e:
        fill.main("abc", "hunt,def")
    assert "unknown kind def" in str(e.value)
    monkeypatch.setattr(fill, "owned", lambda: (_ for _ in ()).throw(LookupError("past the check")))
    with pytest.raises(LookupError):   # a trailing comma names no kind
        fill.main("abc", "hunt,")
    with pytest.raises(SystemExit):
        sw.cmd_ab(argparse.Namespace(lane="nolane", lever="boost", json=False))
    assert "unknown lane 'nolane'" in capsys.readouterr().err


def test_ask_queued_without_bus_or_session_tool_says_how_to_follow(swarm_stack, tmp_path, monkeypatch, capsys):
    import argparse
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    st = swarm_stack({"priv": lane()}, kinds={"scan": ["priv"]})
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "ask_lane_free", lambda *a: False)
    monkeypatch.setattr(sw, "ask_queue_fallback", lambda prompt: "ask-1")
    (tmp_path / "q.txt").write_text("Count to five.\n")
    sw.cmd_ask(argparse.Namespace(prompt_file=str(tmp_path / "q.txt"), lane="scan", max_lines=5, timeout=0, public=False))
    out = capsys.readouterr().out
    assert "follow it with: swarm wait ask-1" in out and "wakes you" not in out, out


def test_nudge_reports_the_number_it_sent(tmp_path, monkeypatch, capsys):
    import argparse, json, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(sw.shutil, "which", lambda name: name)
    answers = iter([True, False])
    monkeypatch.setattr(sw.recipient, "crss_send", lambda *a, **k: next(answers))

    def main():
        ctx = sw._nudge_ctx()
        return sum(map(bool, (ctx.send_fn("a", "one"), ctx.send_fn("b", "refused"))))

    monkeypatch.setattr(sw, "nudge", types.SimpleNamespace(CRSS="crss", NOW=sw.time.time, main=main, ROOT=tmp_path))
    sw.cmd_nudge(argparse.Namespace(id=None, json=True))
    assert json.loads(capsys.readouterr().out)["sent"] == 1
    monkeypatch.setattr(sw.nudge, "main", lambda: None)
    sw.cmd_nudge(argparse.Namespace(id=None, json=False))
    assert capsys.readouterr().out == "nudge: 0 sent\n"


@pytest.mark.parametrize("argv,says", [
    (["score", "nope", "1"], "unknown research question"),
    (["round", "q1", "abc"], "research round: VALUE must be a number"),
    (["round", "q1"], "research round: need QID VALUE"),
    (["new", "q2", "why", "--objective", "o", "--direction", "sideways"], "max or min"),
    (["new", "Bad ID", "why", "--objective", "o"], "bad question id"),
])
def test_research_bad_input_is_one_line(tmp_path, monkeypatch, capsys, argv, says):
    import sys as _sys
    from swarm import cli
    from swarm.addons import research
    research.new_question(tmp_path, "q1", "which?", "more")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "only_installed", lambda *a, **k: None)
    monkeypatch.setattr(_sys, "argv", ["swarm", "research", *argv])
    with pytest.raises(SystemExit) as e:
        cli._main()
    assert says in str(e.value.code) + capsys.readouterr().err
    assert research.load_ledger(tmp_path)["questions"]["q1"]["rounds"] == []


def test_add_and_status_name_a_disk_hold(swarm_stack, tmp_path, monkeypatch, capsys):
    import argparse, sys as _sys
    from conftest import mkrepo
    st = swarm_stack({"free": lane()})
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "only_installed", lambda *a, **k: None)
    reason = "disk has 1 GB free (1%), under tidy.min_free_pct 15% and tidy.min_free_gb 20"
    monkeypatch.setattr(sw._history, "disk_hold", lambda root, tidy=None: reason)
    repo = mkrepo(tmp_path / "repo")
    f = tmp_path / "held.md"
    f.write_text(f"cwd: {repo}\nlane: free\nDo it.\n")
    monkeypatch.setattr(_sys, "argv", ["swarm", "add", str(f)])
    sw._main()
    out = capsys.readouterr().out
    assert "queued held" in out and "tidy.min_free_pct 15%" in out
    sw.cmd_status(argparse.Namespace(ids=["held"], json=False, all=False))
    out = capsys.readouterr().out
    assert "held: " in out and "tidy.min_free_pct 15%" in out


def test_add_eta_gives_a_range_allowing_jobs_placed_ahead(tmp_path, monkeypatch):
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    for i in range(3):
        (tmp_path / "queue" / f"j-{i}.md").write_text(f"cwd: /tmp\nlane: any\nWait {i}.\n")
        os.utime(tmp_path / "queue" / f"j-{i}.md", (1000 + i, 1000 + i))   # queue order is by age: two files written in one clock tick tie
    monkeypatch.setattr(sw, "drain_rate", lambda: 6.0)
    eta = sw.queue_eta("j-2")
    assert "ETA ~30 min to ~60 min (allowing jobs placed ahead" in eta, eta
    monkeypatch.setattr(sw, "drain_rate", lambda: 1.0)
    monkeypatch.setattr(sw, "median_wait", lambda kind: 300)
    eta = sw.queue_eta("j-2")
    assert "ETA ~15 min to ~30 min (allowing jobs placed ahead" in eta, eta

# merged from test_pc_queue_1231.py
"""Paper cuts 1231: waiting reviews before equal/lower priority builds, queue ETA names what is ahead, ls reason column in one pass."""
import argparse, json, os as _pcqueue1231_os, time

from conftest import lane as _pcqueue1231_lane, mkrepo


def _queue(st, tid, repo, body="Fix a.txt and commit.\n", age=60):
    f = st.root / "queue" / f"{tid}.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    _pcqueue1231_os.utime(f, (time.time() - age,) * 2)
    return f


def test_a_waiting_review_is_taken_before_a_build_of_equal_or_lower_priority(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": _pcqueue1231_lane(model="f/a", gateway="a")})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-old", repo, age=120)
    _queue(st, "rv-new", repo, "Review the branch.\n", age=30)
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    assert r.take("a")["id"] == "rv-new"
    _queue(st, "rv-low", repo, "priority: 4\nReview.\n", age=10)
    _queue(st, "fix-high", repo, "priority: 7\nFix.\n", age=5)
    assert r.take("a")["id"] == "fix-high", "a higher-priority build still goes first"


def test_eta_names_the_jobs_placed_ahead(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": _pcqueue1231_lane(model="f/a", gateway="a")})
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-old", repo, age=120)
    _queue(st, "fix-new", repo, age=30)
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw, "drain_rate", lambda: 6.0)
    eta = sw.queue_eta("fix-new")
    assert "placed ahead: fix-old" in eta, eta


def test_ls_has_a_reason_column_computed_once_for_queued_jobs(swarm_stack, tmp_path, monkeypatch, capsys):
    st = swarm_stack({"a": _pcqueue1231_lane(model="f/a", gateway="a")})
    st.load("run")
    repo = mkrepo(tmp_path / "repo")
    _queue(st, "fix-one", repo)
    _queue(st, "fix-two", repo)
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    from swarm.core import claim
    calls = []
    real = claim.taken_slots
    monkeypatch.setattr(claim, "taken_slots", lambda root=None: calls.append(1) or real(root))
    monkeypatch.setattr(claim, "blocked_detail", lambda *a, **k: "repo cap 1/1")
    sw.cmd_ls(argparse.Namespace(json=True))
    out = json.loads(capsys.readouterr().out)
    assert [e["reason"] for e in out if e["state"] == "queued"] == ["repo cap 1/1", "repo cap 1/1"]
    assert len(calls) <= 1
    sw.cmd_ls(argparse.Namespace(json=False))
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split("\t")[-1] == "reason" and "repo cap 1/1" in lines[1]
