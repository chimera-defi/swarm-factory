def test_host_busy_gate_holds_on_load_and_low_memory_and_releases(monkeypatch):
    from swarm.boxes import offload
    notes = []
    class R:
        S = {"load_stop": 2.0, "load_resume": 1.0}
        busy = [False]
        MEM_RESERVE_KB = 0
    r = R()
    r.mem_avail = lambda: 8_000_000
    r.load_limits = lambda: (2.0, 1.0)
    r.note = lambda lane, tid, event, detail="": notes.append(event)
    monkeypatch.setattr(offload, "_run", r)
    monkeypatch.setattr(offload, "mem_floor_kb", lambda: 4_000_000)
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    assert offload.host_busy() is False and r.busy[0] is False
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (5.0, 5.0, 5.0))
    assert offload.host_busy() is True and r.busy[0] is True and notes[-1] == "start hold: high load"
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (1.5, 1.5, 1.5))
    assert offload.host_busy() is True and len(notes) == 1, "the latch holds while load stays above low"
    r.busy[0] = False
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    r.mem_avail = lambda: 3_000_000
    assert offload.host_busy() is True, "low memory holds even below the load stop"
    assert notes[-1] == "start hold: low memory"
    r.busy[0] = False; r.mem_avail = lambda: None
    assert offload.host_busy() is False and offload.mem_ok(), "a host that cannot tell its free memory is not held"
    r.busy[0] = True; r.mem_avail = lambda: 8_000_000
    monkeypatch.setattr(offload.os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    assert offload.host_busy() is False and r.busy[0] is False and notes[-1] == "load ok, starts resumed"


def test_load_gate_takes_the_configured_stop_and_resume(monkeypatch):
    from swarm.boxes import offload
    class R:
        S = {"load_stop": 18, "load_resume": 14}
    monkeypatch.setattr(offload, "_run", R())
    high, low = offload.load_limits()
    assert high == 18.0 and low == 14.0
    R.S = {"load_stop": 1e9, "load_resume": 1e9}
    high, low = offload.load_limits()
    assert high == 1e9 and low == 1e9
