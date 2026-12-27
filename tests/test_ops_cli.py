"""ops_loop.py runs a pass only for arguments it knows (12-23: --help ran a full real pass)."""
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


def test_a_graceful_restart_never_kills_running_jobs_at_the_drain_limit(tmp_path, monkeypatch, capsys):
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
    assert not any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls), calls
    assert any(c[0] == "systemd-run" and "swarm-restart-later" in " ".join(c) for c in calls), calls
    assert (tmp_path / "DRAIN").exists() and "deferred" in capsys.readouterr().out

    # A retry after the jobs finish restarts and clears the restart DRAIN it set itself
    calls.clear()
    monkeypatch.setattr(sw, "drain_wait", lambda: True)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)
    assert not (tmp_path / "DRAIN").exists(), "restart's own DRAIN is cleared once the restart lands"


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
    (tmp_path / "DRAIN").write_text("restart\n")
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
    def now_done(): (tmp_path / "DRAIN").unlink(); (tmp_path / ".restart_pending").unlink()
    for overtake in (now_coming, now_done, lambda: (tmp_path / "DRAIN").unlink()):
        for drained in (True, False):
            calls.clear(); (tmp_path / ".restart_pending").unlink(missing_ok=True); (tmp_path / "DRAIN").unlink(missing_ok=True)
            monkeypatch.setattr(sw, "drain_wait", lambda: overtake() or drained)
            sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
            assert restarted() == 0 and not any(c[0] == "systemd-run" for c in calls) and "standing down" in capsys.readouterr().out
            assert (tmp_path / ".restart_pending").exists() == (overtake is now_coming), "--now keeps its own pending file"


def test_a_restart_waits_only_for_jobs_it_would_cut_off(tmp_path, monkeypatch):
    """Only a recorded box job the next runner adopts is skipped; a job started during the drain without a record (devin box, group, or still setting up) holds the restart up."""
    import json, os, time as _time, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    now = _time.time(); live = tmp_path / "live"; live.mkdir()
    monkeypatch.setattr(sw, "runner", lambda: types.SimpleNamespace(box_record=lambda t: (live / f"{t}.box.json").exists()))
    (tmp_path / "DRAIN").write_text("restart\n"); os.utime(tmp_path / "DRAIN", (now - 600,) * 2); (tmp_path / ".restart_pending").write_text("")
    def job(tid, start, box=False):
        (tmp_path / "taken" / f"{tid}.md").write_text("cwd: /tmp\nlane: any\nwork\n")
        if start: (live / f"{tid}.start").write_text(f"{start}\n")
        if box: (live / f"{tid}.box.json").write_text(json.dumps({}))
    job("box-old", now - 3000, box=True); job("box-setup", now - 60)
    assert sw.restart_waits(sw.drain_since()) == ["box-setup"] and sw.drain_wait(5) is False
    (live / "box-setup.box.json").write_text(json.dumps({}))   # setup finished: adopted on restart now
    assert sw.restart_waits(sw.drain_since()) == [] and sw.drain_wait(5) is True
    job("host-old", now - 3000); job("host-edge", now - 595); job("unknown", None)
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
