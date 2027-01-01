"""Restart recovery, provider requeue and continuation briefs must not run work twice."""
import time

import pytest

from conftest import lane, point_root
from swarm import ops_loop  # noqa: F401  (wires the requeue hooks, as in test_core_dropped)
from swarm.core import requeue as rq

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
    run.pools.lane_stops["laneA"] = time.time() + 900
    run.provider_requeue("laneA", {"id": "s", "cwd": str(root), "brief": "Task", "file": taken})
    assert "`s`" in (root / "STUCK.md").read_text()
    assert not list((root / "queue").glob("s*.md")), "a stuck brief ran again"
    assert (root / "done" / "s.md").exists()


def test_provider_failure_reason_rows_do_not_spend_the_requeue_cap(swarm_stack):
    root, run = _run(swarm_stack)
    taken = root / "taken" / "p.md"
    taken.write_text(f"cwd: {root}\nlane: any\nTask\n")
    run.note("laneA", "p", "failure-reason", "http_500")
    run.note("laneA", "p", "stopped", "provider-retry 1/2")
    run.note("laneA", "p", "failure-reason", "http_500")
    run.pools.lane_stops["laneA"] = time.time() + 900
    run.provider_requeue("laneA", {"id": "p", "cwd": str(root), "brief": "Task", "file": taken})
    retry = root / "queue" / "p-retry.md"
    assert retry.exists(), "provider diagnostics are not attempts; the rerouted brief must stay in the queue"
    assert "lane: laneB" in retry.read_text()
    assert not (root / "STUCK.md").exists()
    assert (root / "done" / "p.md").exists()


def test_requeue_duty_skips_work_folded_into_a_bundle(swarm_stack):
    stack = swarm_stack(LANES)
    root, o = stack.root, stack.load("swarm.ops_loop")
    (root / "done" / "m.md").write_text(f"cwd: {root}\nlane: any\nTask\n")
    (root / "queue-merged").mkdir()
    (root / "queue-merged" / "INDEX.tsv").write_text("merged-sw-x\tm-retry\t2026-12-24T02:36Z\tgroom\n")
    point_root(root, o)
    assert o._has_successor("m"), "the bundle carries this work; a -rq would build it twice"


def _setup(swarm_stack, prev_cap):
    stack = swarm_stack({"laneA": {"cap": 2}, "laneB": {"cap": prev_cap}})
    conf = {"lanes": {"laneA": {"cap": 2}, "laneB": {"cap": prev_cap}}, "kinds": {"build": ["laneA", "laneB"]}}
    (stack.root / "done" / "p.md").write_text(f"cwd: {stack.root}\nlane: any\nTask\n")
    row = {"brief": "p", "job": "p", "lane": "laneA", "class": "fail", "disposition": "needs-requeue"}
    return stack, conf, row


def test_dry_run_lists_each_row_once(swarm_stack):
    """requeue_needs: a dry run lists each row once; a -cont is never pinned to a lane with no slots."""
    stack, conf, row = _setup(swarm_stack, prev_cap=2)
    out = rq.requeue_needs([row], root=stack.root, conf=conf, dry=True)
    assert len(out) == 1, out


def test_cont_never_pinned_to_zero_cap_lane(swarm_stack):
    stack, conf, row = _setup(swarm_stack, prev_cap=0)
    queued = []
    out = rq.requeue_needs([row], root=stack.root, conf=conf, dry=False,
                           add=lambda root, f, tid: (queued.append(f.read_text()), (0, "ok"))[1])
    assert queued and "lane: any" in queued[0], (out, queued)
