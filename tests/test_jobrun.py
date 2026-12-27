"""examples/ssh-server/jobrun: lease-token rollout check, with fake id and sudo/jobctl."""
import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
JOBRUN = ROOT / "examples/ssh-server/jobrun"
SETUP = ROOT / "examples/ssh-server/setup.sh"
TOKEN = "0123456789" + "abcdef"


def _script(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def env(tmp_path):
    id_bin = _script(tmp_path / "id", 'printf "%s\\n" job7\n')
    log = tmp_path / "sudo.log"
    sudo_bin = _script(tmp_path / "sudo",
        'printf "%s\\n" "$*" >> "$SUDO_LOG"\n'
        'exit "${FAKE_CHECK_RC:-0}"\n')
    jobctl = _script(tmp_path / "jobctl", 'exit 99\n')
    conf = tmp_path / "jobctl.conf"
    text = JOBRUN.read_text()
    text = text.replace("/etc/jobctl.conf", str(conf))
    text = text.replace("/usr/bin/id", str(id_bin))
    text = text.replace("/usr/bin/sudo", str(sudo_bin))
    text = text.replace("/usr/local/sbin/jobctl", str(jobctl))
    run = tmp_path / "jobrun"
    run.write_text(text)
    run.chmod(0o755)
    def run_cmd(cmd, *, rc=0, extra=None):
        e = dict(os.environ)
        e.pop("SSH_ORIGINAL_COMMAND", None)
        if cmd is not None:
            e["SSH_ORIGINAL_COMMAND"] = cmd
        e.update(SUDO_LOG=str(log), FAKE_CHECK_RC=str(rc))
        if extra:
            e.update(extra)
        return subprocess.run([str(run)], capture_output=True, text=True, env=e)
    return tmp_path, run_cmd, log, conf, jobctl, sudo_bin


def test_tokenless_command_runs_unchanged_by_default(env):
    _, run_cmd, log, _, _, _ = env
    r = run_cmd("printf '%s' hello")
    assert r.returncode == 0 and r.stdout == "hello"
    assert not log.exists()


def test_jobrun_does_not_assign_path(env):
    _, run_cmd, log, _, _, _ = env
    r = run_cmd('printf %s "$PATH"', extra={"PATH": "/only/this/path"})
    assert r.returncode == 0 and r.stdout == "/only/this/path"
    assert not log.exists()


def test_token_is_checked_before_command_runs(env):
    _, run_cmd, log, _, jobctl, _ = env
    r = run_cmd(f"{TOKEN} printf '%s' ran")
    assert r.returncode == 0 and r.stdout == "ran"
    assert log.read_text().splitlines() == [f"-n {jobctl} check job7 {TOKEN}"]


def test_bad_token_blocks_command(env):
    _, run_cmd, log, _, jobctl, _ = env
    r = run_cmd(f"{TOKEN} printf '%s' STALE", rc=1)
    assert r.returncode == 1 and "STALE" not in r.stdout
    assert log.read_text().splitlines() == [f"-n {jobctl} check job7 {TOKEN}"]


@pytest.mark.parametrize("first", ["0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF", "nothex0123456789"])
def test_only_exact_token_format_is_a_token(env, first):
    tmp, run_cmd, log, _, _, _ = env
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    _script(bin_dir / first, "printf ok\n")
    r = run_cmd(f"{first} ignored", extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"})
    assert r.returncode == 0 and r.stdout == "ok"
    assert not log.exists()


def test_token_without_command_is_rejected(env):
    _, run_cmd, log, _, _, _ = env
    r = run_cmd(TOKEN)
    assert r.returncode != 0
    assert not log.exists()


@pytest.mark.parametrize("conf_body", [None, "JOBRUN_STRICT=0\n"])
def test_strict_off_allows_tokenless(env, conf_body):
    _, run_cmd, log, conf, _, _ = env
    if conf_body is not None:
        conf.write_text(conf_body)
    r = run_cmd("printf '%s' ok")
    assert r.returncode == 0 and r.stdout == "ok"
    assert not log.exists()


def test_strict_on_rejects_tokenless_and_bad_format(env):
    _, run_cmd, log, conf, _, _ = env
    conf.write_text("JOBRUN_STRICT=1\n")
    for cmd in ("printf '%s' no", "0123456789abcde printf '%s' no", None):
        r = run_cmd(cmd)
        assert r.returncode != 0 and "no" not in r.stdout
    assert not log.exists()


def test_strict_on_still_runs_checked_token(env):
    _, run_cmd, log, conf, jobctl, _ = env
    conf.write_text("JOBRUN_STRICT=1\n")
    r = run_cmd(f"{TOKEN} printf '%s' yes")
    assert r.returncode == 0 and r.stdout == "yes"
    assert log.read_text().splitlines() == [f"-n {jobctl} check job7 {TOKEN}"]


def test_jobrun_uses_absolute_id_and_sudo_and_keeps_path():
    text = JOBRUN.read_text()
    assert "\nPATH=" not in text
    assert "/usr/bin/id" in text and "/usr/bin/sudo" in text


def test_setup_installs_jobrun_before_keys_and_prefixes_every_key_line():
    text = SETUP.read_text()
    install = text.index("install -m 755 jobrun /usr/local/sbin/jobrun")
    keys = text.index("/etc/ssh/jobkeys")
    assert install < keys
    assert 'while IFS= read -r key' in text and 'done < "$ADMIN_PUBKEY"' in text
    assert 'command="/usr/local/sbin/jobrun" %s\\n' in text
    assert "JOBRUN_STRICT=0" in text
