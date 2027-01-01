"""A reattached box job whose worktree no longer resolves as a git tree falls back instead of crashing."""

from conftest import lane, mkrepo


def test_reattached_job_with_no_tree_falls_back_without_typeerror(swarm_stack, monkeypatch, tmp_path):
    from swarm.boxes import offload

    st = swarm_stack({"free": lane()})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    monkeypatch.setattr(r, "paused", {})
    monkeypatch.setattr(r, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r._offload, "offload_why", lambda *a: "test")
    monkeypatch.setattr(r, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.pools, "api_key", lambda *a, **k: "testkey")
    monkeypatch.setattr(r.sandbox_a37, "available", lambda: True)
    monkeypatch.setattr(r.sandbox_a37, "opencode_cmd", lambda *a, **k: "cmd")
    monkeypatch.setattr(r.A37_SLOTS, "free", lambda: True)
    notes = []
    monkeypatch.setattr(r, "note", lambda *cells: notes.append(cells))
    monkeypatch.setattr(r._worker, "note", lambda *cells: notes.append(cells))
    offload.BOX_FAILS.clear()
    task = {"id": "rv-x", "cwd": str(repo), "brief": "Review it.\n", "opts": {},
            "_attach": {"model": "m", "variant": None, "t0": 0, "dead": False, "scratch": False}}
    assert r.offload("free", task, None, "Review it.\n", 60) is None
    assert task["host_reason"] == "other: no git tree"
    assert not any("offload failed" in str(cells) for cells in notes)
