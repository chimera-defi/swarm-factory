"""A stranger's install: clone, own HOME, the README steps, one brief run by a stub provider to a commit on a branch. No network.
The clone holds the committed HEAD, so uncommitted changes are not what is tested."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

CODE = pathlib.Path(__file__).resolve().parents[1]
# Drops the scope options and the niceness wrappers, then runs the job: the test host may have no systemd user session.
SYSTEMD_RUN = """while [ $# -gt 0 ]; do case "$1" in --unit|-p) shift 2;; -*) shift;; *) break;; esac; done
[ "$1" = nice ] && shift 3
[ "$1" = ionice ] && shift 2
exec "$@\""""
OPENCODE = "echo done > proof.txt && git add proof.txt && git commit -qm proof && echo 'Added proof.txt and committed.'"


@pytest.mark.skipif(not (shutil.which("uv") and (CODE / ".git").exists()), reason="needs uv and a git checkout")
def test_a_fresh_clone_installs_and_runs_one_job(tmp_path):
    home, bins = tmp_path / "home", tmp_path / "bin"
    (home / ".config/crss").mkdir(parents=True)
    bins.mkdir()
    (bins / "uv").symlink_to(shutil.which("uv"))
    for name, body in {"opencode": OPENCODE, "systemd-run": SYSTEMD_RUN, "systemctl": "exit 0", "crss": "exit 1"}.items():
        (bins / name).write_text(f"#!/bin/sh\n{body}\n")
        (bins / name).chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bins}:/usr/bin:/bin", "SWARM_UV_RUN": "1", "UV_OFFLINE": "1",
           "UV_PYTHON_DOWNLOADS": "never", "UV_CACHE_DIR": str(tmp_path / "uv-cache")}

    def sh(*cmd, cwd):
        done = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, f"{cmd}: {done.stdout[-2000:]}{done.stderr[-2000:]}"
        return done.stdout

    clone, target = tmp_path / "swarm", tmp_path / "project"
    sh("git", "config", "--global", "user.name", "stranger", cwd=tmp_path)
    sh("git", "config", "--global", "user.email", "stranger@example.com", cwd=tmp_path)
    sh("git", "clone", "-q", CODE, clone, cwd=tmp_path)
    sh("git", "init", "-qb", "main", target, cwd=tmp_path)
    sh("git", "commit", "-qm", "init", "--allow-empty", cwd=target)

    config = json.loads((clone / "examples/routing.example.json").read_text())
    config["schedule"].update(load_stop=1e9, load_resume=1e9)   # the test host's load must not decide
    (home / ".config/crss/routing.json").write_text(json.dumps(config))

    sh("./swarm", "deploy", "HEAD", cwd=clone)
    swarm = clone / "current/swarm"
    assert "add" in sh(swarm, "--help", cwd=clone)
    sh(swarm, "status", cwd=clone)
    brief = tmp_path / "brief.md"
    brief.write_text(f"cwd: {target}\nlane: any\nAdd proof.txt and commit it.\n")
    assert "queued hello" in sh(swarm, "add", brief, "--id", "hello", cwd=clone)
    os.utime(clone / "queue/hello.md", (time.time() - 60,) * 2)

    with open(tmp_path / "run.log", "w") as log:
        runner = subprocess.Popen([sys.executable, str(clone / "current/run.py")], cwd=clone, env=env, stdout=log, stderr=log)
        try:
            status = clone / "STATUS.tsv"
            deadline = time.time() + 120
            while time.time() < deadline and runner.poll() is None:
                if status.exists() and any(r.split("\t")[2] == "hello" and r.split("\t")[3].startswith(("ok", "fail"))
                                           for r in status.read_text().splitlines()):
                    break
                time.sleep(1)
        finally:
            runner.terminate()
            runner.wait(timeout=30)
    assert "proof" in sh("git", "log", "--format=%s", "lane/hello-swarm", cwd=target), (clone / "STATUS.tsv").read_text()
