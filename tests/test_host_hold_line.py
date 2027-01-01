# merged from test_host_hold_line_1225.py
"""host_hold_line names the real limit (swarm total, lane caps, box wait) and counts SSH box jobs."""
import types

from swarm import cli


def _line(tmp_path, monkeypatch, conf, run, queue=(), busy="1/49", ssh="", top=None):
    (tmp_path / "live").mkdir(exist_ok=True); (tmp_path / "queue").mkdir(exist_ok=True)
    if busy is not None: (tmp_path / "live" / "a37_busy").write_text(busy)
    if ssh: (tmp_path / "live" / "ssh_dids").write_text("".join(i + "\n" for i in ssh))
    for name, text in queue: (tmp_path / "queue" / name).write_text(text)
    fake = types.SimpleNamespace(
        box_guards=lambda lane: True, offload_why=lambda c, task, tree: "load",
        host_only=lambda tid, opts, cwd, body: bool(opts.get("where") == "host"),
        queued_block=lambda p, root=None: "")
    monkeypatch.setattr(cli, "runner", lambda: fake)
    monkeypatch.setattr(cli, "host_held", lambda root: True)
    monkeypatch.setattr(cli, "running_by_lane", lambda c, root: run)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=top(a[0][2]) if top else str(tmp_path / "repo")))
    monkeypatch.setattr(cli.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    return cli.host_hold_line(conf, tmp_path, {})


def test_swarm_full_and_ssh_busy(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}, "b": {"tool": "opencode", "cap": 2}}, "schedule": {"total": 5}}
    line = _line(tmp_path, monkeypatch, conf, {"a": 1, "b": 4}, ssh=["did1", "did2"])
    assert line == "held: host load 0, boxes 3/49 busy, swarm full 5/5", line


def test_lanes_full(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}, "b": {"tool": "opencode", "cap": 2}}, "schedule": {"total": 10}}
    line = _line(tmp_path, monkeypatch, conf, {"a": 1, "b": 2})
    assert line.endswith(", lanes full"), line


def test_wait_for_box_only_for_briefs_that_could_start(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}, "b": {"tool": "opencode", "cap": 2}}, "schedule": {"total": 10}}
    queue = [("one.md", "cwd: /r\nlane: a\nDo it.\n"), ("two.md", "cwd: /r\nlane: b\nDo it.\n")]
    line = _line(tmp_path, monkeypatch, conf, {"a": 0, "b": 2}, queue=queue)
    assert line == "held: host load 0, boxes 1/49 busy, 0 host only (held by load), 1 box eligible", line


def test_a_queue_held_by_full_lanes_does_not_blame_the_load(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}, "held": {"tool": "opencode", "cap": 2}}, "schedule": {"total": 10}}
    line = _line(tmp_path, monkeypatch, conf, {"a": 1}, queue=[("one.md", "cwd: /r\nlane: a\nDo it.\n")])
    assert line.endswith(", nothing waits for load: 1 on full lanes, 0 on repo limits"), line
    (tmp_path / "OPS_LOOP.log").write_text("tick skip-counter repo_cap=2 starved_peers=3\n")
    assert cli.queue_waits_line(tmp_path, line) == "queue waits: 3 on lane caps, 2 on repo limits"
    assert "host load" in cli.queue_waits_line(tmp_path)


def test_ssh_busy_counts_only_non_empty_lines(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}}, "schedule": {"total": 10}}
    line = _line(tmp_path, monkeypatch, conf, {"a": 0}, ssh=["did1", "", "did2"])
    assert line.endswith("boxes 3/49 busy, 0 host only (held by load), 0 box eligible"), line


def test_pinned_non_opencode_lane_waits_for_a_box(tmp_path, monkeypatch):
    conf = {"lanes": {"d": {"tool": "devin", "cap": 1}}, "schedule": {"total": 10}}
    queue = [("one.md", "cwd: /r\nlane: d\nDo it.\n")]
    line = _line(tmp_path, monkeypatch, conf, {"d": 0}, queue=queue)
    assert line.endswith(", 0 host only (held by load), 1 box eligible"), line


def test_host_only_briefs_are_split_from_box_eligible_ones(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 4}}, "schedule": {"total": 10}}
    queue = [("pinned.md", "cwd: /r\nlane: a\nwhere: host\nDo it.\n"),
             ("plain.md", "cwd: /r\nlane: a\nDo it.\n"),
             ("nogit.md", "cwd: /tmp\nlane: a\nDo it.\n")]
    line = _line(tmp_path, monkeypatch, conf, {"a": 0}, queue=queue, top=lambda cwd: "" if cwd == "/tmp" else "/r")
    assert line == "held: host load 0, boxes 1/49 busy, 2 host only (held by load), 1 box eligible", line


def test_show_hold_box_eligible_line_gives_busy_boxes_and_queue_position(tmp_path, monkeypatch):
    from swarm.boxes import offload
    from swarm.core import claim
    import os
    (tmp_path / "live").mkdir(); (tmp_path / "queue").mkdir()
    (tmp_path / "live" / "a37_busy").write_text("2/49")
    (tmp_path / "queue" / "first.md").write_text("cwd: /r\nlane: a\nDo it.\n")
    (tmp_path / "queue" / "second.md").write_text("cwd: /r\nlane: a\nDo it.\n")
    for at, name in enumerate(("first", "second"), 1): os.utime(tmp_path / "queue" / f"{name}.md", (at, at))
    fake = types.SimpleNamespace(
        running=[], host_only=offload.host_only, repo_path=lambda cwd, *a: "/r",
        load_limits=lambda: (24.0, 16.0), mem_ok=lambda: True)
    monkeypatch.setattr(claim, "_run", fake); monkeypatch.setattr(offload, "_run", fake)
    monkeypatch.setattr(offload, "host_pin", lambda *a, **k: None)
    monkeypatch.setattr(claim, "repo_slot", lambda *a: (False, "k"))
    for name in ("_cap_reason", "_overlap_reason", "_cooling_reason"): monkeypatch.setattr(claim, name, lambda *a, **k: "")
    monkeypatch.setattr(claim, "draining", lambda root=None: "")
    monkeypatch.setattr(claim, "_host_held", lambda root=None: True)
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    line = claim.blocked_detail("/r", {}, "Do it.", "second", root=tmp_path)
    assert line.startswith("hold (box eligible): host load hold; waiting for "), line
    assert line.endswith("; boxes 2/49 busy, queue position 2 of 2"), line


def test_show_hold_names_host_only_or_box_eligible(tmp_path, monkeypatch):
    from swarm.boxes import offload
    from swarm.core import claim
    fake = types.SimpleNamespace(running=[], host_only=offload.host_only, repo_path=lambda cwd, *a: "/r" if cwd == "/r" else "")
    monkeypatch.setattr(claim, "_run", fake); monkeypatch.setattr(offload, "_run", fake)
    monkeypatch.setattr(offload, "host_pin", lambda *a, **k: None)
    monkeypatch.setattr(claim, "repo_slot", lambda *a: (False, "k"))
    monkeypatch.setattr(claim, "_cap_reason", lambda *a, **k: "")
    monkeypatch.setattr(claim, "_overlap_reason", lambda *a, **k: "")
    monkeypatch.setattr(claim, "_cooling_reason", lambda *a, **k: "")
    monkeypatch.setattr(claim, "draining", lambda root=None: "")
    monkeypatch.setattr(claim, "_host_held", lambda root=None: True)
    held = "host load hold; waiting for host load under the resume threshold"
    assert claim.blocked_detail("/r", {"where": "host"}, "Do it.", "pinned-1", root=tmp_path) == f"hold (host only): {held}"
    boxed = "host load under the resume threshold or a free box slot"
    assert claim.blocked_detail("/tmp", {}, "Do it.", "nogit-1", root=tmp_path) == f"hold (box eligible): host load hold; waiting for {boxed}"
    assert claim.blocked_detail("/r", {}, "Do it.", "plain-1", root=tmp_path) == f"hold (box eligible): host load hold; waiting for {boxed}"

def test_box_eligible_briefs_counted_box_even_when_no_box_slot_is_free(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 4}}, "schedule": {"total": 10}}
    queue = [("plain.md", "cwd: /r\nlane: a\nDo it.\n")]
    monkeypatch.setattr(cli, "runner", lambda: types.SimpleNamespace(
        box_guards=lambda lane: False, offload_why=lambda c, task, tree: "", host_only=lambda tid, opts, cwd, body: False,
        queued_block=lambda p, root=None: ""))
    (tmp_path / "live").mkdir(); (tmp_path / "queue").mkdir(); (tmp_path / "queue" / "plain.md").write_text(queue[0][1])
    monkeypatch.setattr(cli.offload, "boxes_configured", lambda: True)   # a box backend exists, it just has no free slot
    monkeypatch.setattr(cli, "host_held", lambda root: True)
    monkeypatch.setattr(cli, "running_by_lane", lambda c, root: {"a": 0})
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="/r"))
    monkeypatch.setattr(cli.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    assert cli.host_hold_line(conf, tmp_path, {}).endswith(", 0 host only (held by load), 1 box eligible")


def test_no_box_configured_names_the_load_limit_only(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.offload, "boxes_configured", lambda: False)
    monkeypatch.setattr(cli.offload, "_own_providers", lambda: [])
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}}, "schedule": {"total": 10, "load_stop": 24}, "sandbox": {"provider": []}}
    assert _line(tmp_path, monkeypatch, conf, {"a": 0}, busy="0/4") == "held: host load 0 (schedule.load_stop 24)"


def test_swarm_full_says_why_running_can_exceed_the_total(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 6}, "b": {"tool": "opencode", "cap": 3}}, "schedule": {"total": 5}}
    line = _line(tmp_path, monkeypatch, conf, {"a": 4, "b": 3})
    assert line == "held: host load 0, boxes 1/49 busy, swarm full 7/5 (2 over schedule.total: jobs that started before a cap/total change or reattached boxes)", line


def test_box_work_waiting_on_after_or_full_box_lanes_is_not_blamed_on_load(tmp_path, monkeypatch):
    conf = {"lanes": {"a": {"tool": "opencode", "cap": 1}, "h": {"tool": "opencode", "cap": 1}}, "schedule": {"total": 10}}
    (tmp_path / "live").mkdir(); (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "next.md").write_text("cwd: /r\nlane: any\nafter: first\nDo it.\n")
    (tmp_path / "queue" / "plain.md").write_text("cwd: /r\nlane: any\nDo it.\n")
    monkeypatch.setattr(cli, "runner", lambda: types.SimpleNamespace(
        host_only=lambda *a: False, queued_block=lambda p, root=None: "", after_block=lambda tid, ids: "wait",
        box_block_reason=lambda c: "host only" if c == "h" else ""))
    monkeypatch.setattr(cli.offload, "boxes_configured", lambda: True)
    monkeypatch.setattr(cli, "host_held", lambda root: True)
    monkeypatch.setattr(cli, "running_by_lane", lambda c, root: {"a": 1})
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="/r"))
    monkeypatch.setattr(cli.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    assert cli.host_hold_line(conf, tmp_path, {}).endswith(", nothing waits for load: 1 on full lanes, 1 on repo limits")

# merged from test_hostload_box_1229.py
"""Under a host load hold a box-eligible brief pinned to a lane no box can take stayed queued
while boxes were idle ('held: host load 20, boxes 12/49 busy, 9 box eligible'); the floor pass now relanes it
to any so a boxing lane starts it on a box, host floor slots stay for host-only work."""
import os
import time

from conftest import lane, mkrepo

from swarm.core import worker


def test_a_box_denied_lanes_pinned_box_eligible_brief_goes_to_a_box_during_a_host_hold(swarm_stack, tmp_path, monkeypatch):
    lanes = {
        "denied": lane(tool="opencode", model="h/m", gateway="h", cap=4, privacy="any", keep_pins="always",
                       key="/nonexistent", base_url="https://api.example.test", offload_key=False),
        "boxer": lane(tool="opencode", model="b/m", gateway="g", cap=4, privacy="any"),
    }
    st = swarm_stack(lanes, tick={"offload_load": 4, "offload_jobs": 99, "host_floor": 3},
                     schedule={"host_jobs": 12, "load_stop": 18, "load_resume": 14},
                     sandbox={"provider": ["agent37"]})
    r, w = st.load("run"), st.load("swarm.core.worker")
    r.SPACING = 0
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(os, "getloadavg", lambda: (20.0, 20.0, 20.0))
    monkeypatch.setattr(r, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r._offload, "mem_avail", lambda: 64_000_000)
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    assert r.box_block_reason("denied") and not r.box_block_reason("boxer")
    f = st.root / "queue" / "b1.md"
    f.write_text(f"cwd: {repo}\nlane: denied\nDo the thing and test it.\n")
    os.utime(f, (time.time() - 700,) * 2)
    r.pools.active.update(denied=0, boxer=0); r.pools.look_after.clear(); r.start_due.clear(); r.HOST.clear()
    assert r.host_hold("denied") and r.host_floor() and not r.host_full()
    assert w._claim("denied", "h") is None, "the hold stands on the denied lane itself"
    text = f.read_text()
    assert "lane: any" in text, "the hold relanes the pinned box-eligible brief to any instead of holding it"
    t = w._claim("boxer", "g")
    assert t and t["id"] == "b1" and t["box_only"], "a free box starts the box-eligible brief during the host hold"
    assert "host" not in r.start_due, "the box start does not use up the host start gap"


def test_live_file_pin_hint_says_a_box_needs_the_file_in_git(tmp_path, monkeypatch):
    fake = types.SimpleNamespace(host_only_reason=lambda tid, opts, cwd, body: {"kind": "brief names a live file", "line": 1, "text": "spawn/"})
    monkeypatch.setattr(cli, "runner", lambda: fake)
    line = cli.host_only_line("exit-spawn-1", {"cwd": str(tmp_path)}, "Work in spawn/ now.\n")
    assert line.startswith("host only: brief names a live file (line 1: spawn/)"), line
    assert "git add it (git add -f if git ignores it)" in line, line
