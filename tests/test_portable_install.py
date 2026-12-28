"""ASKS 1005: one list of outside programs with one host installer, honest doctor/status, a missing session runner,
a missing systemd user session, mergiraf check order, and unknown telemetry without opencode.db."""
import json, pathlib, subprocess, sys

import pytest

from conftest import lane, mkrepo

CODE = pathlib.Path(__file__).resolve().parents[1]

from swarm.core import needs, settings
from swarm.core.landing import branch as branch_mod
from swarm.core import telemetry_parse

CLAUDE = {"c": {**lane(tool="claude"), "model": "sonnet"}}
OPENCODE = {"c": {**lane(tool="opencode"), "model": "test/m"}}
BASE = ("git", "uv", "python3")


def _cfg(tmp_path, lanes, **extra):
    r = json.loads((CODE / "examples/routing.example.json").read_text())
    r["lanes"] = lanes
    r["kinds"] = {k: list(lanes) for k in ("build", "review", "scan")}
    r["site"].update(extra.pop("site", {}))
    r.update(extra)
    p = tmp_path / "routing.json"
    p.write_text(json.dumps(r))
    return p


def _bins(tmp_path, names):
    """A PATH holding only these stand-ins: nothing of this machine's own programs can decide the test."""
    d = tmp_path / "bin"
    d.mkdir(parents=True, exist_ok=True)
    bodies = {"git": 'echo "git version 2.43.0"', "crss": 'echo "$@" >> "$0.calls"; echo "[]"'}
    for n in names:
        p = d / n
        p.write_text("#!/bin/sh\n" + bodies.get(n, f'echo "{n} 1.0.0"') + "\n")
        p.chmod(0o755)
    return d


def _session_brief(tmp_path):
    (tmp_path / "state" / "taken").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "taken" / "j1.md").write_text("cwd: /w\nsession: desk\nfix it\n")


def _run(tmp_path, cfg, bin_dir, *args):
    root = tmp_path / "state"
    for n in ("queue", "taken", "done", "out", "work", "live", "reports"):
        (root / n).mkdir(parents=True, exist_ok=True)
    env = {"HOME": str(tmp_path / "home"), "PATH": str(bin_dir), "SWARM_ROUTING": str(cfg), "SWARM_ROOT": str(root),
           "SWARM_COPY_ACTS": "1", "SWARM_UV_RUN": "1"}
    return subprocess.run([sys.executable, str(CODE / "swarm"), *args], env=env, capture_output=True, text=True, timeout=60)


def test_one_declared_list_takes_lane_programs_from_the_adapters(tmp_path, monkeypatch):
    own = tmp_path / "tools.manifest"
    own.write_text("# name|version|method|source|cmd\nwidget|1.0|apt|widget-pkg|widget --version\ngone|1|absent|x|x\nodd|1|hand|y|odd -v\n")
    monkeypatch.setenv("SWARM_ROUTING", str(_cfg(tmp_path, CLAUDE, sandbox={"ssh": {"tools": str(own)}})))
    import swarm.app  # noqa: F401  (names the adapters)
    rows = {r["name"]: r for r in needs.rows()}
    for n in ("git", "uv", "python3", "systemd-session"):
        assert rows[n]["role"] == "needed" and rows[n]["install"] and rows[n]["loss"], n
    for n in ("opencode", "claude", "codex", "grok"):
        assert rows[n]["role"] == "lane" and rows[n]["install"].startswith("npm install -g ") and rows[n]["loss"], n
    assert rows["widget"]["install"] == "apt-get install -y widget-pkg" and rows["odd"]["install"] == "" and "gone" not in rows


def test_host_install_dry_run_takes_needed_and_configured_lane_programs(tmp_path):
    cfg, bins = _cfg(tmp_path, CLAUDE), _bins(tmp_path, BASE)
    r = _run(tmp_path, cfg, bins, "doctor", "--install", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "install claude: npm install" in r.stdout and "install codex" not in r.stdout and "install mergiraf" not in r.stdout
    r = _run(tmp_path, cfg, bins, "doctor", "--install", "--all", "--dry-run")
    assert "install codex: npm install" in r.stdout and "install mergiraf: cargo install" in r.stdout, r.stdout


def test_doctor_lists_found_and_missing(tmp_path):
    r = _run(tmp_path, _cfg(tmp_path, CLAUDE), _bins(tmp_path, BASE), "doctor")
    assert r.returncode == 0, r.stderr
    lines = {l.split()[0]: l for l in r.stdout.splitlines() if l.strip()}
    assert "found 2.43.0" in lines["git"]
    assert "missing" in lines["claude"] and "npm install -g @anthropic-ai/claude-code" in lines["claude"] and "without it" in lines["claude"]
    assert "missing" in lines["systemd-session"] and "missing" in lines["session-runner"]


def test_doctor_lane_and_status_name_a_missing_program(tmp_path):
    cfg, bins = _cfg(tmp_path, CLAUDE), _bins(tmp_path, BASE)
    r = _run(tmp_path, cfg, bins, "doctor", "c")
    out = (r.stdout + r.stderr).strip().splitlines()
    assert r.returncode != 0 and len(out) == 1 and "missing claude" in out[0] and "npm install" in out[0], out
    r = _run(tmp_path, cfg, bins, "status")
    assert r.returncode == 0, r.stderr
    assert "unusable: missing claude" in r.stdout


@pytest.mark.parametrize("cli, said", [("", "set site.session_cli"), ("no-such-runner", "no-such-runner is not installed")])
def test_session_commands_without_a_runner_say_so_in_one_line(tmp_path, cli, said):
    cfg, bins = _cfg(tmp_path, OPENCODE, site={"session_cli": cli}), _bins(tmp_path, BASE)
    _session_brief(tmp_path)
    for args in (("peek", "j1"), ("send", "j1", "hi"), ("wait", "j1", "--timeout", "1"), ("nudge",)):
        r = _run(tmp_path, cfg, bins, *args)
        out = (r.stdout + r.stderr).strip().splitlines()
        assert r.returncode != 0 and len(out) == 1 and said in out[0], (args, out)


def test_empty_session_cli_messages_nobody_even_with_crss_on_path(tmp_path):
    cfg, bins = _cfg(tmp_path, OPENCODE, site={"session_cli": ""}), _bins(tmp_path, BASE + ("crss",))
    _session_brief(tmp_path)
    for args in (("send", "j1", "hi"), ("peek", "j1"), ("nudge",)):
        r = _run(tmp_path, cfg, bins, *args)
        assert r.returncode != 0 and "set site.session_cli" in r.stdout + r.stderr, (args, r.stdout, r.stderr)
    code = ("from swarm.core import notify; import subprocess\n"
            "print(notify.CRSS == '', notify.live_sessions() == frozenset(), notify.crss_send(notify.CRSS, subprocess.run, 'desk', 'hi'))")
    env = {"HOME": str(tmp_path / "home"), "PATH": str(bins), "SWARM_ROUTING": str(cfg), "PYTHONPATH": str(CODE / "src")}
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["True", "True", "False"], (r.stdout, r.stderr)
    assert not (bins / "crss.calls").exists()


def test_job_stops_once_on_a_missing_program_session_runner_or_systemd(tmp_path, swarm_stack, fake_bin, monkeypatch):
    st = swarm_stack({"oc": lane(tool="opencode", model="test/m")})
    run = st.load("run")

    def job(tid, **opts):
        task = {"id": tid, "cwd": str(tmp_path), "brief": "x\n", "opts": opts}
        state = run.run("oc", task)[0]
        assert task.get("no_retry") is True, state
        return state

    monkeypatch.setattr(run, "CRSS", "")
    assert "session runner is not installed" in job("sess1", session="desk")
    monkeypatch.setattr(needs, "available", lambda name: "")
    assert job("missing1").startswith("fail missing tool opencode: npm install")
    monkeypatch.setattr(needs, "available", lambda name: "/x/" + str(name))
    monkeypatch.setattr(needs, "systemd_user_ok", lambda: False)
    state = job("sd1")
    assert state.startswith("fail no systemd user session") and "linger" in state


def test_deploy_without_a_systemd_user_session_is_refused_with_the_fix(tmp_path):
    r = _run(tmp_path, _cfg(tmp_path, OPENCODE), _bins(tmp_path, BASE), "deploy", "HEAD")
    assert r.returncode != 0 and "systemd user session" in r.stderr and "linger" in r.stderr and "Traceback" not in r.stderr


def test_mergiraf_attributes_are_not_written_when_the_program_is_missing(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(branch_mod, "_mergiraf_exe", lambda: "")
    assert branch_mod._prep_repo(repo) is False
    att = repo / ".git" / "info" / "attributes"
    assert not att.exists() or "merge=mergiraf" not in att.read_text()
    att.write_text("* merge=mergiraf\n*.csv text\n")
    assert branch_mod._prep_repo(repo) is False
    assert att.read_text() == "*.csv text\n"


def test_a_run_with_no_token_record_has_unknown_cost():
    assert telemetry_parse.job_cost({}, None, None) == (None, "unknown", None)
    assert telemetry_parse.job_cost({}, 10, 5) == (0.0, "free", None)


def test_flyrouter_notify_program_missing_is_one_line(tmp_path, monkeypatch, capsys):
    from swarm.adapters import probe
    monkeypatch.setattr(probe, "_load", lambda: {"lanes": {"f": {"gateway": "flyrouter", "key": "k", "cap": 1}}})
    monkeypatch.setattr(probe, "_probe_key", lambda key: key)
    monkeypatch.setattr(probe, "_flyrouter_get", lambda path, key: {"total_usage": 3.5})
    monkeypatch.setattr(probe._config, "save_routing", lambda mut: mut({"lanes": {"f": {"cap": 1}}}))
    monkeypatch.setattr(settings, "alert_cmd", lambda *a: [str(tmp_path / "missing-notify")])
    assert probe.flyrouter_guard() == 1
    assert "is not installed" in capsys.readouterr().out.splitlines()[-1]


def test_messages_without_a_session_cli_never_name_crss(tmp_path):
    cfg, bins = _cfg(tmp_path, OPENCODE, site={"session_cli": ""}), _bins(tmp_path, BASE + ("crss",))
    _session_brief(tmp_path)
    (tmp_path / "w").mkdir()
    brief = tmp_path / "b.md"
    brief.write_text(f"cwd: {tmp_path / 'w'}\nlane: any\nby: desk\nDo the work and run its narrow test.\n")
    r = _run(tmp_path, cfg, bins, "add", str(brief), "--id", "j02")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "crss" not in out.lower() and "CRSS_SESSION" not in out, out
    r = _run(tmp_path, cfg, bins, "wait", "j1", "--on-done")
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "crss" not in out.lower() and "CRSS_SESSION" not in out, out


def test_doctor_install_dry_run_works_before_a_config_exists(tmp_path):
    bins = _bins(tmp_path, BASE)
    r = _run(tmp_path, tmp_path / "missing.json", bins, "doctor", "--install", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "install systemd-session" in r.stdout and "routing file" not in r.stdout + r.stderr, r.stdout + r.stderr


def test_report_commands_without_telemetry_say_so_in_one_line(tmp_path):
    cfg, bins = _cfg(tmp_path, OPENCODE), _bins(tmp_path, BASE)
    for args in (("now",), ("tokens", "--out", str(tmp_path / "t.md")), ("unlanded",), ("digest", "--print")):
        r = _run(tmp_path, cfg, bins, *args)
        out = (r.stdout + r.stderr).strip().splitlines()
        assert r.returncode != 0 and len(out) == 1 and "no telemetry" in out[0] and "Traceback" not in out[0], (args, out)


def test_sudo_install_starts_the_invoking_users_session(monkeypatch, capsys):
    monkeypatch.setattr(needs.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "operator")
    monkeypatch.setattr(needs, "rows", lambda: [needs._row(*next(r for r in needs.PROGRAMS if r[0] == "systemd-session"))])
    monkeypatch.setattr(needs, "found", lambda row: (False, ""))
    assert needs.install({}, dry=True) == 0
    command = capsys.readouterr().out
    assert 'loginctl enable-linger "$SUDO_USER"' in command
    assert 'runuser -u "$SUDO_USER"' in command
    assert "XDG_RUNTIME_DIR=" in command and "systemctl --user" in command
