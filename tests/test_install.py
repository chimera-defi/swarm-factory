"""A stranger's install: docs/AGENT_SETUP.md followed command by command in an empty home, with a stub model, until the branch is merged.
No network, except on CI, where the first deploy goes through the real `uv run`. The clone holds the committed HEAD, so uncommitted changes are not what is tested."""
import json
import os
import pathlib
import re
import shutil
import sqlite3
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
OPENCODE = """case "$*" in *broken.txt*) echo boom; exit 1;;
*VERDICT*) echo 'Read the diff: one new file. VERDICT: land';;
*) echo done > proof.txt && git add proof.txt && git commit -qm proof && echo 'Added proof.txt and committed.';; esac"""


def steps():
    """{step number: its code blocks} of the setup page."""
    page = (CODE / "docs/AGENT_SETUP.md").read_text()
    return {int(n): re.findall(r"```\w+\n(.*?)```", body, re.S) for n, body in re.findall(r"(?ms)^## (\d+)\. (.*?)(?=^## |\Z)", page)}


def test_the_setup_systemd_commands_forward_swarm_routing():
    page = (CODE / "docs/AGENT_SETUP.md").read_text()
    cmds = [line for line in page.splitlines() if line.startswith("systemd-run --user --unit=swarm")]
    assert len(cmds) >= 2 and all('--setenv=SWARM_ROUTING="$SWARM_ROUTING"' in c for c in cmds), cmds


@pytest.mark.skipif(not (shutil.which("uv") and (CODE / ".git").exists()), reason="needs uv and a git checkout")
def test_the_setup_page_leads_a_stranger_to_a_merged_job(tmp_path):
    home, bins, project = tmp_path / "home", tmp_path / "bin", tmp_path / "home/workspace/project"
    project.mkdir(parents=True); bins.mkdir()
    (bins / "uv").symlink_to(shutil.which("uv"))
    for name, body in {"opencode": OPENCODE, "systemd-run": SYSTEMD_RUN, "systemctl": "exit 0", "crss": "exit 1"}.items():
        (bins / name).write_text(f"#!/bin/sh\n{body}\n")
        (bins / name).chmod(0o755)
    env = {"HOME": str(home), "TMPDIR": str(tmp_path), "PATH": f"{bins}:/usr/bin:/bin", "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
           **({} if os.environ.get("CI") else {"SWARM_UV_RUN": "1", "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never"})}

    def sh(text, cwd):
        done = subprocess.run(["bash", "-ec", text], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
        assert done.returncode == 0, f"{text}: {done.stdout[-2000:]}{done.stderr[-2000:]}"
        return done.stdout

    sh("git config --global user.name stranger; git config --global user.email stranger@example.com", home)
    sh("git init -qb main; git commit -qm init --allow-empty", project)
    step, swarm = steps(), home / "swarm"

    sh(re.sub(r"https://\S+", str(CODE), step[2][0]), home)
    routing = home / ".config/swarm/routing.json"
    config = json.loads(routing.read_text()) | json.loads("{" + step[3][0] + "}")
    config["landing"]["tests"]["project"] = "test -f proof.txt"
    config["schedule"].update(load_stop=1e9, load_resume=1e9)   # the test host's load must not decide
    routing.write_text(json.dumps(config))
    sh("./swarm config --check", swarm)

    assert "local" in sh(step[4][0], swarm)
    with open(tmp_path / "run.log", "w") as out:
        runner = subprocess.Popen(["bash", "-c", "exec " + step[5][0]], cwd=swarm, env=env, stdout=out, stderr=out)
        try:
            (swarm / "first.md").write_text(step[6][0].replace("/absolute/path/to/project", str(project)).replace("One small change:", "Add proof.txt and commit it."))
            assert re.search(r"\tok\t.*commits=1", sh(step[6][1], swarm)), (tmp_path / "run.log").read_text()
            deadline = time.time() + 180
            while "rv=land" not in (row := sh("current/swarm status first", swarm)) and time.time() < deadline: time.sleep(2)
            assert "rv=land" in row, (swarm / "STATUS.tsv").read_text()
            train = sh("current/swarm train", swarm)
        finally:
            runner.terminate()
            runner.wait(timeout=30)
    assert "Merge lane/first-swarm" in sh("git log --oneline -3", project), train
    assert (project / "proof.txt").read_text() == "done\n"


@pytest.mark.skipif(not (shutil.which("uv") and (CODE / ".git").exists()), reason="needs uv and a git checkout")
def test_a_fresh_clone_installs_and_runs_one_job(tmp_path):
    home, bins, hosts = tmp_path / "home", tmp_path / "bin", tmp_path / "hosts.log"
    (home / ".config/crss").mkdir(parents=True)
    bins.mkdir()
    (bins / "uv").symlink_to(shutil.which("uv"))
    for name, body in {"opencode": OPENCODE, "systemd-run": SYSTEMD_RUN, "systemctl": "exit 0", **dict.fromkeys(("ssh", "scp", "rsync", "curl"), f'echo "$0 $*" >> {hosts}; exit 1')}.items():
        (bins / name).write_text(f"#!/bin/sh\n{body}\n")
        (bins / name).chmod(0o755)
    env = {"HOME": str(home), "TMPDIR": str(tmp_path), "PATH": f"{bins}:/usr/bin:/bin", "SWARM_UV_RUN": "1", "UV_OFFLINE": "1",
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

    def ledger():
        """STATUS.tsv and the telemetry failures and jobs rows, for a failing assertion."""
        status = clone / "STATUS.tsv"
        out = ["STATUS.tsv:\n" + (status.read_text() if status.exists() else "(absent)")]
        db = clone / "telemetry.db"
        if not db.exists(): return "\n".join(out + ["telemetry.db: (absent)"])
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            for label, sql in (("failures", "SELECT job, lane, cause, blame, ts FROM failures ORDER BY ts"),
                               ("jobs", "SELECT job, lane, ok, fail_cause, ended FROM jobs ORDER BY ended")):
                try: rows = con.execute(sql).fetchall()
                except sqlite3.Error as e: rows = [("error", str(e))]
                out.append(f"{label} rows: {rows}")
        finally: con.close()
        return "\n".join(out)

    def reports(when):
        """Each public command works or says in a line what to configure: never a traceback."""
        out = {}
        for line in ("fails", "sql SELECT+1", "sql SELECT+*+FROM+jobs", "stats", "pulse", "study", "bench", "digest", "doctor", "asks", "news",
                     "nudge nosuch hello", "search hello", "deploy nosuchref", "tick", "nosuchcommand", "fw-meter"):
            done = subprocess.run([str(swarm), *(w.replace("+", " ") for w in line.split())], cwd=clone, env=env, capture_output=True, text=True, timeout=300)
            text = done.stdout + done.stderr
            assert text.strip() or done.returncode == 0, f"{when}: {line} failed without a word"
            assert "Traceback" not in text and not re.search(r"\b\w+Error: ", text), f"{when}: {line}: {text[-1500:]}"
            out[line] = (done.returncode, text)
        assert all(out[ok][0] == 0 for ok in ("fails", "sql SELECT+1", "stats", "pulse", "tick")), out
        for bad in ("nudge nosuch hello", "deploy nosuchref", "nosuchcommand", "fw-meter"):
            assert out[bad][0] != 0 and len(out[bad][1].strip().splitlines()) == 1, out[bad]
        return out

    assert not (clone / "telemetry.db").exists()
    reports("no job yet")
    assert not hosts.exists() or not hosts.read_text(), "an install with nothing configured reaches no other host"
    brief = tmp_path / "brief.md"
    brief.write_text(f"cwd: {target}\nlane: any\nAdd proof.txt and commit it.\n")
    assert "queued hello" in sh(swarm, "add", brief, "--id", "hello", cwd=clone)
    brief.write_text(f"cwd: {target}\nlane: any\nAdd broken.txt and commit it.\n")
    sh(swarm, "add", brief, "--id", "broken", cwd=clone)
    for name in ("hello", "broken"): os.utime(clone / f"queue/{name}.md", (time.time() - 60,) * 2)

    with open(tmp_path / "run.log", "w") as log:
        runner = subprocess.Popen([sys.executable, str(clone / "current/swarm"), "run"], cwd=clone, env=env, stdout=log, stderr=log)
        try:
            status = clone / "STATUS.tsv"
            deadline = time.time() + 120
            while time.time() < deadline and runner.poll() is None:
                rows = [r.split("\t") for r in status.read_text().splitlines()] if status.exists() else []
                if {r[2] for r in rows if r[3].startswith(("ok", "fail"))} >= {"hello", "broken"}: break
                time.sleep(1)
        finally:
            runner.terminate()
            runner.wait(timeout=30)
    rows = [r.split("\t") for r in status.read_text().splitlines()] if status.exists() else []
    assert {r[2] for r in rows if r[3].startswith(("ok", "fail"))} >= {"hello", "broken"}, (runner.returncode, ledger())
    assert "proof" in sh("git", "log", "--format=%s", "lane/hello-swarm", cwd=target), (clone / "STATUS.tsv").read_text()
    config["site"]["passthrough"] = {"tickets": ["echo", "my tracker"]}
    (home / ".config/crss/routing.json").write_text(json.dumps(config))
    assert sh(swarm, "tickets", "open", cwd=clone).strip() == "my tracker open"
    out = reports("two jobs done")
    assert "broken" in out["fails"][1] and "hello" not in out["fails"][1], (out["fails"], ledger())
    assert "hello" in out["sql SELECT+*+FROM+jobs"][1], ledger()
