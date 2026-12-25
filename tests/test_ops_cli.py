"""ops_loop.py runs a pass only for arguments it knows (12-23: --help ran a full real pass)."""
import pytest

from conftest import lane


@pytest.mark.parametrize("argv,code", [(["--help"], 0), (["--hlep"], 2), (["status"], 2), (["--train", "--tune"], 2), (["--d"], 2), (["--tr"], 2)])
def test_other_arguments_run_nothing(swarm_stack, argv, code, capsys):
    o = swarm_stack({"free": lane()}).load("ops_loop")
    with pytest.raises(SystemExit) as e: o.cli(argv)
    assert e.value.code == code


def test_every_command_is_a_named_function():
    """The swarm script swaps each handler for its own copy by name; a lambda keeps cli's globals, which have no ROOT."""
    from swarm import cli
    assert [r[0] for r in cli.COMMANDS if getattr(cli, r[2].__name__, None) is not r[2]] == []


def test_known_arguments_pick_their_pass(swarm_stack):
    o = swarm_stack({"free": lane()}).load("ops_loop")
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
    assert 'swarm = "swarm_cli:main"' in pyproject and 'swarm-run = "run:main"' in pyproject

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
        r = subprocess.run(["uv", "run", "python", "-c", "import run; assert callable(run.main)"], cwd=repo, env=uenv, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_tick_land_skip_by_land_ready_age(tmp_path, monkeypatch):
    import argparse, importlib.machinery, importlib.util, os, pathlib, time
    repo = pathlib.Path(__file__).resolve().parents[1]

    def run_tick(age_s):
        ld = importlib.machinery.SourceFileLoader("swarm_tick_mod", str(repo / "swarm"))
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


def _load_swarm_cli(tmp_path, monkeypatch, live=(), mailboxes=("alice", "desk-b")):
    import importlib.machinery, importlib.util, json, pathlib
    from swarm.core import notify as recipient
    repo = pathlib.Path(__file__).resolve().parents[1]
    ld = importlib.machinery.SourceFileLoader("swarm_ondone_cli_mod", str(repo / "swarm"))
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
    return sw


def test_on_done_rejects_unresolvable_asker(tmp_path, monkeypatch, capsys):
    import argparse
    sw = _load_swarm_cli(tmp_path, monkeypatch, live=("swarm-map-1224",))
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
    sw = _load_swarm_cli(tmp_path, monkeypatch, live=("swarm-map-1224",))
    (tmp_path / "queue" / "j1.md").write_text("cwd: /tmp\nlane: free\nDo work\n")
    monkeypatch.setenv("CRSS_SESSION", "ah_swarm-map-1224")
    monkeypatch.delenv("TMUX", raising=False)

    handle = sw.cmd_wait(argparse.Namespace(ids=["j1"], timeout=None, on_done=True))
    assert handle == "on-done j1"
    out = capsys.readouterr().out
    assert "done_push will wake you" in out
    assert "by: ah_swarm-map-1224" in (tmp_path / "queue" / "j1.md").read_text()

    # Bare session name matches an existing by: run:ah_<same> header
    (tmp_path / "queue" / "j2.md").write_text("cwd: /tmp\nlane: free\nby: run:ah_swarm-map-1224\nDo work\n")
    monkeypatch.setenv("CRSS_SESSION", "swarm-map-1224")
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

    # Within MIN_GAP without --now: schedules deferred restart via systemd-run, does not restart service yet
    monkeypatch.setattr(sw, "service_age", lambda: 60)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert any(c[0] == "systemd-run" for c in calls) and not any(c[:3] == ["systemctl", "--user", "restart"] for c in calls)

    # Past MIN_GAP: plain restart drains first, then restarts service and clears non-manual DRAIN
    calls.clear(); drained = []
    monkeypatch.setattr(sw, "service_age", lambda: sw.MIN_GAP + 60)
    monkeypatch.setattr(sw, "drain_wait", lambda: drained.append(True) or True)
    sw.cmd_restart(argparse.Namespace(now=False, no_restart=False))
    assert drained == [True]
    assert any(c[:4] == ["systemctl", "--user", "restart", "swarm.service"] for c in calls)


def test_job_show_shows_skip_reason(tmp_path, monkeypatch, capsys):
    import argparse, types
    sw = _load_swarm_cli(tmp_path, monkeypatch)
    (tmp_path / "done" / "rv-a-1.md").write_text("cwd: /tmp\nlane: any\nReview.\n")
    (tmp_path / "STATUS.tsv").write_text("12:00Z\t-\trv-a-1\tskipped\treview verdict already exists\t2026-12-24T12:00Z\n")
    monkeypatch.setattr(sw, "hooks", types.SimpleNamespace(run=types.SimpleNamespace(queued_block=lambda qp, root: "")))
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
    monkeypatch.setattr(sw, "hooks", types.SimpleNamespace(run=types.SimpleNamespace(queued_block=lambda qp, root: "")))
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
