"""Restart recovery, provider requeue and continuation briefs must not run work twice."""
import time

import pytest

from conftest import lane, point_root

LANES = {"laneA": lane(), "laneB": lane()}


def _run(swarm_stack):
    stack = swarm_stack(LANES)
    run = stack.load("run")
    point_root(stack.root, run)
    return stack.root, run


@pytest.mark.parametrize("why", ["provider-retry 2/2 -> laneB", "model not found -> laneB"])
def test_restart_does_not_revive_a_brief_already_requeued_as_retry(swarm_stack, why):
    root, run = _run(swarm_stack)
    (root / "done" / "p.md").write_text(f"cwd: {root}\nlane: any\nTask\n")
    (root / "queue" / "p-retry.md").write_text(f"cwd: {root}\nlane: laneB\nTask\n")
    run.note("laneA", "p", "stopped", why)
    run.recover_taken()
    assert sorted(f.name for f in (root / "queue").glob("*.md")) == ["p-retry.md"], "the job would run twice"


def test_a_brief_parked_stuck_is_not_put_back_in_the_queue(swarm_stack):
    root, run = _run(swarm_stack)
    taken = root / "taken" / "s.md"
    taken.write_text(f"cwd: {root}\nlane: any\nTask\n")
    for _ in range(3): run.note("laneA", "s", "fail rc=1", "x")
    run.lane_stops["laneA"] = time.time() + 900
    run.provider_requeue("laneA", {"id": "s", "cwd": str(root), "brief": "Task", "file": taken})
    assert "`s`" in (root / "STUCK.md").read_text()
    assert not list((root / "queue").glob("s*.md")), "a stuck brief ran again"
    assert (root / "done" / "s.md").exists()


def test_requeue_duty_skips_work_folded_into_a_bundle(swarm_stack):
    stack = swarm_stack(LANES)
    root, o = stack.root, stack.load("swarm.ops_loop")
    (root / "done" / "m.md").write_text(f"cwd: {root}\nlane: any\nTask\n")
    (root / "queue-merged").mkdir()
    (root / "queue-merged" / "INDEX.tsv").write_text("merged-sw-x\tm-retry\t2026-12-24T02:36Z\tgroom\n")
    point_root(root, o)
    assert o._has_successor("m"), "the bundle carries this work; a -rq would build it twice"
