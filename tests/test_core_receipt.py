"""A receipt round-trips through JSON and survives an overwrite."""
import json
import sys
from dataclasses import asdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core.receipt import Receipt, receipt_path, write_receipt  # noqa: E402


def _sample() -> Receipt:
    return Receipt(
        task="neon-w1-receipt-1223",
        attempt=2,
        lane="flash",
        provider="fireworks",
        model_asked="accounts/fireworks/models/deepseek-v4p1-flash",
        model_used="accounts/fireworks/models/deepseek-v4p1-flash",
        where="box",
        box_id="bx-7",
        queued=1_700_000_000.0,
        start=1_700_000_010.0,
        end=1_700_000_040.0,
        rc=0,
        result="ok",
        cause="",
        tokens={"fresh": 1200, "cached": 300, "output": 800, "reasoning": 500},
        cost_usd=0.0123,
        cost_source="meter",
        base_sha="a" * 40,
        head_sha="b" * 40,
        files_changed=["src/swarm/core/receipt.py"],
        tests_run=["tests/test_core_receipt.py"],
        verdict="pass",
        mem_kb=4096,
        cpu_s=12.5,
        frame="build",
    )


def test_round_trip(tmp_path):
    path = receipt_path(tmp_path, "job-1")
    assert path == tmp_path / "job-1.json"
    write_receipt(path, _sample())
    assert json.loads(path.read_text()) == asdict(_sample())


def test_atomic_overwrite_leaves_no_temp_file(tmp_path):
    path = tmp_path / "job-2.json"
    write_receipt(path, _sample())
    first = path.read_text()
    changed = _sample()
    changed.verdict = "fail"
    changed.rc = 1
    write_receipt(path, changed)
    assert json.loads(path.read_text()) == asdict(changed)
    assert [p.name for p in tmp_path.iterdir()] == ["job-2.json"]
    assert path.read_text() != first


def test_session_receipt_checks_output_commit_and_keep(tmp_path):
    import os, subprocess, time
    from swarm.core import worker
    repo = tmp_path / "repo"
    repo.mkdir()
    git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git("add", "a.txt"); git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")

    assert worker.keeps_session({"opts": {"keep": "yes"}}) is True
    assert worker.keeps_session({"opts": {"keep": "no"}}) is False

    # output: receipt requires a file newer than job start
    out = repo / "report.md"
    start = time.time()
    task_out = {"cwd": str(repo), "opts": {"output": "report.md"}}
    assert "missing" in (worker.session_receipt(task_out, None, start) or "")
    out.write_text("old\n"); os.utime(out, (start - 10, start - 10))
    assert "older" in (worker.session_receipt(task_out, None, start) or "")
    os.utime(out, (start + 10, start + 10))
    assert worker.session_receipt(task_out, None, start) is None

    # without check:/output:, requires a new commit on the branch
    task_git = {"cwd": str(repo), "start": base, "opts": {}}
    assert "no new commit" in (worker.session_receipt(task_git, (str(repo), str(repo), "lane/s-swarm", base), start) or "")
    (repo / "a.txt").write_text("changed\n"); git("add", "a.txt"); git("commit", "-qm", "work")
    assert worker.session_receipt(task_git, (str(repo), str(repo), "lane/s-swarm", base), start) is None
