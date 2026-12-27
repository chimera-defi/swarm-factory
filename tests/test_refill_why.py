"""A refill run that queues nothing names each refused candidate with its gate, at most 20 lines."""
import importlib.util, pathlib, types

REPO = pathlib.Path(__file__).resolve().parent.parent


def _fill():
    spec = importlib.util.spec_from_file_location("fill_why_probe", REPO / "src/swarm/fill.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    m.REFUSED.clear(); m.WHY.clear()
    return m


def test_a_refused_candidate_is_named_with_its_gate(tmp_path):
    fill = _fill()
    fill.HOLD = {str(tmp_path / "held")}; fill.OWNED = set()
    assert fill.add("hunt-held-r1", str(tmp_path / "held"), "any", "x") == 0
    assert fill.refusal_lines() == ["refused hunt-held-r1: hold"]


def test_refusal_lines_are_capped_at_twenty(tmp_path):
    fill = _fill()
    for i in range(25): fill._ref("owned", f"hunt-r{i}")
    lines = fill.refusal_lines()
    assert len(lines) == 20 and lines[0] == "refused hunt-r0: owned", lines


def test_standing_fill_names_each_queue_full_candidate(tmp_path):
    from swarm.core import queue as Q
    repos = [f"r{i}" for i in range(25)]
    fillmod = types.SimpleNamespace(KIND={"hunt": "x"}, skip_kinds=lambda R: set())
    sw = types.SimpleNamespace(load=lambda: {"tick": {"refill_below": 120}}, offpeak_backlog=lambda R, h, now: False)
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, sw=sw, queued_count=lambda supply=True: 200, jload=lambda p, d: d,
                                fillmod=lambda: fillmod, sweep_repos=lambda R: repos, loop_due=Q.loop_due)
    out = Q.standing_fill({}, env=env)
    parts = out.split(" | ")
    assert parts[0] == "queue 200 full; gates refused: queue_full=25", out
    assert parts[1] == "refused hunt:r0: queue_full" and len(parts) == 21, out
