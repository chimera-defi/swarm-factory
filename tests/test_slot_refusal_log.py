"""The runner logs, once a minute at most, why free slots refused the oldest queued brief.

Hermetic: temp dirs and routing config only, no network or live state.
Run: uv run --frozen python -m pytest tests/test_slot_refusal_log.py -q
"""
import os
import pathlib
import time

from conftest import lane, mkrepo

LANES = {"pub": lane(tool="opencode", model="test/pub", gateway="test", cap=1, privacy="public")}


def _old(root, name, text):
    f = pathlib.Path(root) / "queue" / f"{name}.md"
    f.write_text(text)
    os.utime(f, (time.time() - 120,) * 2)
    return f


def test_free_slot_refusal_of_the_oldest_queued_brief_is_logged_once_a_minute(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    worker = stack.load("swarm.core.worker")
    repo = mkrepo(tmp_path / "repo")
    _old(root, "priv", f"cwd: {repo}\nlane: any\nread ~/secrets/crss_gateway.key\n")
    run.running.clear()
    run.pools.active.update({k: 0 for k in run.pools.active})
    worker._refusal_throttle["at"] = 0.0
    log = pathlib.Path(root) / "SLOT_REFUSALS.log"

    assert worker.record_slot_refusal() is True
    lines = log.read_text().splitlines()
    assert len(lines) == 1, lines
    assert "id=priv" in lines[0] and "refusals=" in lines[0] and "lanes=" in lines[0], lines[0]
    assert "pub=0/1" in lines[0], lines[0]

    assert worker.record_slot_refusal() is False, "throttled: once a minute at most"
    assert len(log.read_text().splitlines()) == 1

    worker._refusal_throttle["at"] = 0.0
    worker._refusal_throttle["at"] = time.time() - 120   # a minute passed: it logs again, rotated small
    assert worker.record_slot_refusal() is True
    assert len(log.read_text().splitlines()) == 2


def test_no_log_when_the_oldest_brief_is_takable_or_the_queue_is_empty(swarm_stack, tmp_path):
    repo_path = tmp_path / "repo"
    stack = swarm_stack(LANES, repos={"safe": [str(repo_path)]})
    root, run = stack.root, stack.load("run")
    worker = stack.load("swarm.core.worker")
    repo = mkrepo(repo_path)
    run.running.clear()
    run.pools.active.update({k: 0 for k in run.pools.active})
    worker._refusal_throttle["at"] = 0.0
    log = pathlib.Path(root) / "SLOT_REFUSALS.log"

    _old(root, "good", f"cwd: {repo}\nlane: any\nEdit a.py and commit it.\n")
    assert worker.record_slot_refusal() is False, "a free slot would take the oldest brief: nothing refused"
    assert not log.exists()

    (root / "queue" / "good.md").unlink()
    worker._refusal_throttle["at"] = 0.0
    assert worker.record_slot_refusal() is False, "an empty queue refuses nothing"
    assert not log.exists()


def test_taken_during_scan_does_not_end_tick(swarm_stack, monkeypatch):
    stack = swarm_stack(LANES)
    stack.load("run")
    worker = stack.load("swarm.core.worker")
    f = _old(stack.root, "taken", "lane: any\nFix foo.py.\n")
    glob = pathlib.Path.glob

    def claim_after_listing(path, pattern):
        yield from glob(path, pattern)
        if path == f.parent and f.exists():
            f.rename(path.parent / "taken" / f.name)

    monkeypatch.setattr(pathlib.Path, "glob", claim_after_listing)
    assert worker.record_slot_refusal() is False
    assert not f.exists()


def test_oldest_waiting_on_after_is_logged(swarm_stack, tmp_path):
    repo = mkrepo(tmp_path / "repo")
    stack = swarm_stack(LANES, repos={"safe": [str(repo)]})
    run = stack.load("run")
    worker = stack.load("swarm.core.worker")
    _old(stack.root, "dependent", f"cwd: {repo}\nlane: any\nafter: input\nEdit foo.py.\n")
    _old(stack.root, "input", f"cwd: {repo}\nlane: any\nprivacy: private\nEdit bar.py.\n")
    assert run.take("pub") is None
    assert worker.record_slot_refusal()
    line = (stack.root / "SLOT_REFUSALS.log").read_text()
    assert "id=dependent" in line and "refusals=after" in line
