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


def test_run_session_needs_a_receipt_reminds_once_reaps_before_wip_and_keeps_if_asked(swarm_stack, monkeypatch, tmp_path):
    from conftest import lane
    from swarm.core import worker
    st = swarm_stack({"free": lane(model="m", gateway="g")})
    st.load("run"); worker = st.load("swarm.core.worker")
    events = []
    class R:
        returncode = 0; stdout = ""; stderr = ""
    def crss(*a, **k):
        events.append((a[0], a[1] if len(a) > 1 else ""))
        if a[0] == "peek": return R()
        return R()
    monkeypatch.setattr(worker, "_crss", crss)
    monkeypatch.setattr(worker, "_crss_has", lambda *a: False)
    monkeypatch.setattr(worker._execute, "receipt", lambda *a, **k: "no-change")
    dirty = ["dirty"]
    monkeypatch.setattr(worker, "git", lambda *a: dirty[0])
    tree = (str(tmp_path), str(tmp_path), "lane/sc1-swarm", "base")
    monkeypatch.setattr(worker._execute, "save_wip", lambda *a, **k: events.append(("save_wip", a[1]["id"])))

    # no receipt: one reminder, then fail no_receipt, session reaped before WIP is saved
    task = {"id": "sc1", "cwd": str(tmp_path), "brief": "b\n", "t_start": 1.0, "opts": {"output": str(tmp_path / "missing.md")}}
    state, _got, _log = worker.run_session("free", task, tree, "b\n", 30, "owner-sc1")
    assert state == "fail no_receipt"
    assert [e for e in events if e[0] == "send"] == [("send", "owner-sc1")]
    assert [e[0] for e in events if e[0] in ("reap", "save_wip")] == ["reap", "save_wip"]

    # a fresh output: is a receipt: ok, no reminder, no WIP
    events.clear(); dirty[0] = ""; out = tmp_path / "report.md"; out.write_text("done\n")
    task_ok = {"id": "sc2", "cwd": str(tmp_path), "brief": "b\n", "t_start": 1.0, "opts": {"output": str(out)}}
    state, _got, _log = worker.run_session("free", task_ok, tree, "b\n", 30, "owner-sc2")
    assert state == "ok" and not [e for e in events if e[0] in ("send", "save_wip")]

    # keep: yes leaves the session up and saves no WIP beside it
    events.clear(); dirty[0] = "dirty"
    task_keep = {"id": "sc3", "cwd": str(tmp_path), "brief": "b\n", "t_start": 1.0, "opts": {"keep": "yes", "output": str(tmp_path / "missing2.md")}}
    state, _got, _log = worker.run_session("free", task_keep, tree, "b\n", 30, "owner-sc3")
    assert state == "fail no_receipt" and task_keep.get("kept") is True
    assert not [e for e in events if e[0] in ("reap", "save_wip")]
