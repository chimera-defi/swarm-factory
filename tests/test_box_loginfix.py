#!/usr/bin/env python3
"""Hermetic tests for the ssh box login fix: slow-login logind restart with evidence, and the persisted failed-release retry."""
import json, os, pathlib, subprocess, sys, tempfile, time

import pytest


@pytest.fixture()
def box(tmp_path, monkeypatch):
    root = pathlib.Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    from swarm.boxes import ssh
    binp = tmp_path / "bin"; binp.mkdir()
    argv = tmp_path / "argv.log"; argv.write_text("")
    restarts = tmp_path / "restarts.log"; restarts.write_text("")
    jobctl = tmp_path / "jobctl.log"; jobctl.write_text("")
    (binp / "ssh").write_text('''#!/usr/bin/env python3
import os, subprocess, sys, time
a = sys.argv[1:]
with open(os.environ["FAKE_SSH_ARGV"], "a") as f: f.write("\\0".join(a) + "\\n")
time.sleep(float(os.environ.get("FAKE_LOGIN_SLEEP", "0")))
i = 0
while i < len(a) and a[i] in ("-i", "-o", "-p"): i += 2
rest = a[i + 1:]
if rest[:2] == ["test", "-x"]: sys.exit(0)
if rest[:3] == ["sudo", "-n", "systemctl"]:
    with open(os.environ["FAKE_RESTARTS"], "a") as f: f.write(" ".join(rest) + "\\n")
    sys.exit(0)
if rest[:2] == ["sudo", "-n"]:
    j = rest[3:]
    with open(os.environ["FAKE_JOBCTL"], "a") as f: f.write(" ".join(j) + "\\n")
    if j[0] == "release" and os.environ.get("FAKE_RELEASE_FAIL"):
        sys.exit(3)
    sys.exit(0)
if rest[:2] == ["timeout", "5"]:
    sys.exit(int(os.environ.get("FAKE_LOGINCTL_RC", "0")))
sys.exit(subprocess.run(["bash", "-c", " ".join(rest)]).returncode)
''')
    (binp / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{binp}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_ARGV", str(argv))
    monkeypatch.setenv("FAKE_RESTARTS", str(restarts))
    monkeypatch.setenv("FAKE_JOBCTL", str(jobctl))
    cfg = tmp_path / "routing.json"
    cfg.write_text(json.dumps({"sandbox": {"ssh": {"host": "box.test", "slots": 2}}}))
    from swarm.core import config as _config
    monkeypatch.setattr(_config, "PATH", cfg)
    monkeypatch.setattr(ssh, "_probe", {"host": None, "at": 0, "ok": False})
    monkeypatch.setattr(ssh, "_LIVE", lambda: tmp_path / "live")
    monkeypatch.setattr(ssh, "_restart_next", {})
    return ssh, tmp_path, argv, restarts, jobctl


def _probe_now(ssh):
    ssh._probe.update(host=None, at=0, ok=False)


def test_slow_login_with_logind_cause_restarts_it(box, monkeypatch, caplog):
    ssh, tmp, argv, restarts, jobctl = box
    monkeypatch.setenv("FAKE_LOGIN_SLEEP", "3")
    monkeypatch.setenv("FAKE_LOGINCTL_RC", "1")
    monkeypatch.setattr(ssh, "LOGIN_SLOW_S", 1.0)
    _probe_now(ssh)
    assert ssh.reachable() is True
    lines = restarts.read_text().splitlines()
    assert lines and "systemctl restart systemd-logind" in lines[-1], lines
    assert any("logind restarted" in r.getMessage() for r in caplog.records)


def test_cooldown_holds_ten_minutes(box, monkeypatch, caplog):
    ssh, tmp, argv, restarts, jobctl = box
    monkeypatch.setenv("FAKE_LOGIN_SLEEP", "3")
    monkeypatch.setenv("FAKE_LOGINCTL_RC", "1")
    monkeypatch.setattr(ssh, "LOGIN_SLOW_S", 1.0)
    _probe_now(ssh)
    assert ssh.reachable() is True
    assert len(restarts.read_text().splitlines()) == 1
    ssh._restart_next["box.test"] = time.monotonic() + 6000
    _probe_now(ssh)
    assert ssh.reachable() is True
    assert len(restarts.read_text().splitlines()) == 1, "restarted inside the 10-minute hold"
    assert any("skipped" in r.getMessage() for r in caplog.records)


def test_logind_answering_means_no_restart(box, monkeypatch, caplog):
    ssh, tmp, argv, restarts, jobctl = box
    monkeypatch.setenv("FAKE_LOGIN_SLEEP", "3")
    monkeypatch.setenv("FAKE_LOGINCTL_RC", "0")
    monkeypatch.setattr(ssh, "LOGIN_SLOW_S", 1.0)
    _probe_now(ssh)
    assert ssh.reachable() is True
    assert restarts.read_text() == ""
    assert any("logind answers" in r.getMessage() for r in caplog.records)


def test_no_login_within_the_limit_restarts_nothing(box, monkeypatch, caplog):
    ssh, tmp, argv, restarts, jobctl = box
    monkeypatch.setenv("FAKE_LOGIN_SLEEP", "30")
    monkeypatch.setattr(ssh, "LOGIN_MAX_S", 2.0)
    monkeypatch.setattr(ssh, "LOGIN_SLOW_S", 1.0)
    _probe_now(ssh)
    assert ssh.reachable() is False
    assert restarts.read_text() == ""
    assert any("cannot restart anything" in r.getMessage() for r in caplog.records)


def test_failed_release_is_retried_by_the_next_readiness_check(box, monkeypatch):
    ssh, tmp, argv, restarts, jobctl = box
    live = tmp / "live"; live.mkdir()
    (live / "ssh_dids").write_text("job7.abc123.jx\n")
    monkeypatch.setenv("FAKE_RELEASE_FAIL", "1")
    n, failed = ssh.release_leftovers(live)
    assert n == 0 and failed == ["job7.abc123.jx"]
    pend = live / "ssh_release_pending"
    assert pend.exists() and pend.read_text().split()[:2] == ["job7", "abc123"], pend.read_text()
    before = len(jobctl.read_text().splitlines())
    monkeypatch.delenv("FAKE_RELEASE_FAIL")
    ssh.down()
    assert pend.read_text() == "", "pending release not retried"
    assert len(jobctl.read_text().splitlines()) > before
    assert jobctl.read_text().splitlines()[-1].endswith("release job7 abc123")


def test_pending_release_expiry_and_concurrent_append(box, monkeypatch):
    ssh, tmp, *_ = box
    path = tmp / "live" / "ssh_release_pending"
    path.parent.mkdir(exist_ok=True)
    path.write_text("expired old 1\nlegacy valid\n")
    calls = []
    def release(action, user, token, timeout):
        calls.append((user, token))
        ssh.record_pending("new", "token")
    monkeypatch.setattr(ssh, "_jobctl", release)
    assert ssh._retry_pending() == 1
    assert calls == [("legacy", "valid")]
    assert path.read_text().split()[:2] == ["new", "token"]


def test_restart_timeout_hides_host(box, monkeypatch, caplog):
    ssh, *_ = box
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(["ssh", "box.test"], 60)
    monkeypatch.setattr(ssh.subprocess, "run", timeout)
    ssh._restart_logind("box.test")
    assert "box.test" not in caplog.text
