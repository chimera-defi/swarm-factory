"""requeue_needs: a dry run lists each row once; a -cont is never pinned to a lane with no slots."""
from swarm import ops_loop  # noqa: F401  (wires the requeue hooks, as in test_core_dropped)
from swarm.core import requeue as rq


def _setup(swarm_stack, prev_cap):
    stack = swarm_stack({"laneA": {"cap": 2}, "laneB": {"cap": prev_cap}})
    conf = {"lanes": {"laneA": {"cap": 2}, "laneB": {"cap": prev_cap}}, "kinds": {"build": ["laneA", "laneB"]}}
    (stack.root / "done" / "p.md").write_text(f"cwd: {stack.root}\nlane: any\nTask\n")
    row = {"brief": "p", "job": "p", "lane": "laneA", "class": "fail", "disposition": "needs-requeue"}
    return stack, conf, row


def test_dry_run_lists_each_row_once(swarm_stack):
    stack, conf, row = _setup(swarm_stack, prev_cap=2)
    out = rq.requeue_needs([row], root=stack.root, conf=conf, dry=True)
    assert len(out) == 1, out


def test_cont_never_pinned_to_zero_cap_lane(swarm_stack):
    stack, conf, row = _setup(swarm_stack, prev_cap=0)
    queued = []
    out = rq.requeue_needs([row], root=stack.root, conf=conf, dry=False,
                           add=lambda root, f, tid: (queued.append(f.read_text()), (0, "ok"))[1])
    assert queued and "lane: any" in queued[0], (out, queued)
