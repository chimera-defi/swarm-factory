import types


def _setup(monkeypatch, heavy="big brief", host_file=False, blocked=""):
    from swarm.boxes import offload
    run = types.SimpleNamespace(API_TOOLS=("subq", "hamster"), HEAVY_BYTES=10_000_000, git=lambda *a, **k: "", status_rows=lambda *a, **k: [])
    monkeypatch.setattr(offload, "_run", run)
    monkeypatch.setattr(offload.pools, "R", {"lanes": {"free": {"tool": "opencode"}, "subq": {"tool": "subq"}, "keyed": {"tool": "opencode", "key": "~/k"}}, "tick": {}})
    monkeypatch.setattr(offload.pools, "LANES", {"free": ("m", "g", True, 1), "subq": ("m", "g", True, 1), "keyed": ("m", "g", True, 1)})
    monkeypatch.setattr(offload, "heavy", lambda lane, task, tree: heavy)
    monkeypatch.setattr(offload, "box_slot_free", lambda *a: False)
    monkeypatch.setattr(offload, "boxes_configured", lambda: True)
    monkeypatch.setattr(offload, "box_block_reason", lambda lane: blocked)
    monkeypatch.setattr(offload, "host_file_brief", lambda *a: host_file)
    monkeypatch.setattr(offload, "same_path_brief", lambda *a: False)
    monkeypatch.setattr(offload.mirror, "lane_may", lambda lane: True)
    offload.BOX_FAILS.clear(); offload.BOX_WAIT.clear()
    return offload


def test_heavy_brief_without_a_box_slot_is_held_not_run_on_host(monkeypatch):
    offload = _setup(monkeypatch)
    tree = (None, None, None, None)
    task = {"id": "x-1", "opts": {}, "brief": "run the whole test suite"}
    assert offload.heavy_host_hold("free", task, tree) is True
    pinned = {"id": "x-2", "opts": {"where": "host"}, "brief": "run the whole test suite"}
    assert offload.heavy_host_hold("free", pinned, tree) is False, "a pinned where:host brief still runs on the host"
    api = {"id": "x-3", "opts": {}, "brief": "run the whole test suite"}
    assert offload.heavy_host_hold("subq", api, tree) is False, "an API-tool lane has no local cgroup cap to hit"
    monkeypatch.setattr(offload, "box_slot_free", lambda *a: True)
    assert offload.heavy_host_hold("free", task, tree) is False, "a free box slot takes the heavy brief"
    monkeypatch.setattr(offload, "box_slot_free", lambda *a: False)
    monkeypatch.setattr(offload, "heavy", lambda lane, task, tree: "")
    light = {"id": "x-4", "opts": {}, "brief": "fix the parser bug"}
    assert offload.heavy_host_hold("free", light, tree) is False, "a light brief may run on the host"


def test_a_heavy_brief_with_no_box_backend_is_not_held_forever(monkeypatch):
    offload = _setup(monkeypatch)
    monkeypatch.setattr(offload, "boxes_configured", lambda: False)
    task = {"id": "x-5", "opts": {}, "brief": "run the whole test suite"}
    assert offload.heavy_host_hold("free", task, (None, None, None, None)) is False, "nothing to wait for: run on the host as before"


def test_a_heavy_brief_never_moves_to_a_host_only_or_failed_box_path(monkeypatch):
    offload = _setup(monkeypatch)
    tree = (None, None, None, None)
    task = {"id": "x-6", "opts": {}, "brief": "run the whole test suite"}
    offload.BOX_FAILS["x-6"] = 2
    assert offload.heavy_host_hold("free", task, tree) is False, "two failed boxes fall back to the host"
    offload.BOX_FAILS.clear()
    monkeypatch.setattr(offload, "box_block_reason", lambda lane: "lane cannot run on box: lane key stays on host")
    assert offload.heavy_host_hold("free", task, tree) is False, "a key that stays on the host cannot wait for a box"
    monkeypatch.setattr(offload, "box_block_reason", lambda lane: "")
    monkeypatch.setattr(offload, "host_file_brief", lambda *a: True)
    assert offload.heavy_host_hold("free", task, tree) is False, "a brief naming host-only files can never run on a box"


def test_a_box_that_stays_unreachable_holds_the_brief_only_for_the_wait_limit(monkeypatch):
    offload = _setup(monkeypatch)
    now, rows = [1000.0], []
    offload._run.zdr_guard = lambda L: None
    offload._run.git = lambda *a, **k: "abc"
    offload._run.note = lambda *a: rows.append(a)
    monkeypatch.setattr(offload, "box_available", lambda: False)
    monkeypatch.setattr(offload.pools, "paused", {})
    monkeypatch.setattr(offload.time, "time", lambda: now[0])
    task = {"id": "x-7", "opts": {}, "brief": "run the whole test suite"}
    run = lambda: offload.offload("free", task, ("r", "r", None, None), task["brief"], 60)
    assert run() == ("held", "-", "-")
    now[0] += offload.BOX_WAIT_S - 1
    assert run() == ("held", "-", "-") and len(rows) == 2
    now[0] += 1
    assert run() is None and task["host_reason"] == "other: boxes unavailable", "past the limit it starts on the host"
