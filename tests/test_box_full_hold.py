import types


def _offload_setup(monkeypatch, notes, now, why="ssh box full by load (load 14.50, inflight 3, cores 12, slots 14)"):
    from swarm.boxes import offload
    run = types.SimpleNamespace(
        note=lambda lane, tid, event, detail="": notes.append((lane, tid, event, detail)),
        cancel_requested=lambda tid: False, draining=lambda: "", scrub=lambda s: s,
    )
    monkeypatch.setattr(offload, "_run", run)
    monkeypatch.setattr(offload, "ssh_admit_why", lambda: why)
    monkeypatch.setattr(offload, "_scrub_box_error", lambda task, e: str(e))
    monkeypatch.setattr(offload.time, "time", lambda: now[0])
    offload.BOX_FULL.clear()
    return offload


def test_full_server_hold_notes_once_with_load_numbers_and_retries_after_wait(monkeypatch):
    notes, now = [], [1000.0]
    offload = _offload_setup(monkeypatch, notes, now, why="ssh box full by load (load 14.50, inflight 3, cores 12, slots 14)")
    wait_s = offload.settings.get("sandbox.box_wait_s")
    task = {"id": "scan-1", "opts": {}, "brief": "scan the tree"}
    e = RuntimeError("ssh box acquire failed: jobctl: no free user in swarm")
    log = types.SimpleNamespace(name="scan-1.free.log")
    for _ in range(2):
        assert offload._offload_ssh_busy("free", task, log, e, lambda: None) == ("held", "-", "scan-1.free.log")
        now[0] += 60
    assert len(notes) == 1 and notes[0][2] == "box full"
    assert "load 14.50" in notes[0][3] and "inflight 3" in notes[0][3], notes[0]
    assert task["_box_hold_until"] == 1000.0 + wait_s

    now[0] = 1000.0 + wait_s
    assert offload._offload_ssh_busy("free", task, log, e, lambda: None) == ("held", "-", "scan-1.free.log")
    assert len(notes) == 2 and "load 14.50" in notes[1][3], notes
    assert task["_box_hold_until"] == now[0] + wait_s


def test_full_box_hold_backoff_runs_until_box_wait_s_and_clears_when_a_slot_frees(monkeypatch):
    from swarm.core import claim, worker
    tid, now, until = "scan-2", 2000.0, 2000.0 + 3600.0
    monkeypatch.setattr(worker.time, "time", lambda: now)
    worker.holds.pop(tid, None); worker.cooling.clear()
    task = {"id": tid, "_box_hold_until": until}
    worker.cooling[tid] = now + 120
    worker._hold_backoff(task)
    assert worker.cooling[tid] == until, "the requeue waits out box_wait_s, not the short generic cooling"
    assert "_box_hold_until" not in task

    free = [False]
    claim._run = types.SimpleNamespace(cooling={tid: until}, BOX_FULL={tid: (now, until)}, box_slot_free=lambda: free[0])
    assert claim._cooling_reason(tid) == "cooling"
    free[0] = True
    assert claim._cooling_reason(tid) == "", "a free box slot ends the backoff before box_wait_s"
