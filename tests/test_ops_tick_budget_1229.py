"""The ops tick has a soft wall budget: refresh duties always run, slow duties resume next tick, nothing is lost."""
from swarm import ops_loop


def _duty(name, calls, fail=False):
    def f(st, day=None):
        calls.append(name)
        if fail: raise RuntimeError("boom")
        return f"{name} done"
    f.__name__ = name
    return f


def test_tick_budget_defers_the_rest_and_resumes_next_tick(monkeypatch):
    calls, lines, clock = [], [], [0.0]
    ds = [_duty(n, calls) for n in ("telemetry_tick", "pulse_snapshot", "status_snap", "digest", "groom_unreviewed", "landing", "tidy")]
    monkeypatch.setattr(ops_loop, "time", type("T", (), {"monotonic": staticmethod(lambda: clock[0]), "strftime": staticmethod(__import__("time").strftime), "gmtime": staticmethod(__import__("time").gmtime)}))
    def guard(st, duty, day=None):
        clock[0] += 0.01
        return duty(st, day)
    monkeypatch.setitem(vars(ops_loop), "guard_duty", guard)
    monkeypatch.setattr(ops_loop, "log_line", lambda duty, text: lines.append((duty, text)))
    monkeypatch.setattr(ops_loop, "put", lambda *a: None)
    st = {}
    ops_loop.run_duties(st, ds=ds, budget=0.055)
    assert calls == ["telemetry_tick", "pulse_snapshot", "status_snap", "digest", "groom_unreviewed", "landing"]
    assert st["_tick_next"] == 2
    assert any(d == "tick" and "next tidy" in t for d, t in lines)
    calls.clear(); lines.clear()
    ops_loop.run_duties(st, ds=ds, budget=0)
    assert calls == ["telemetry_tick", "pulse_snapshot", "status_snap", "digest", "tidy", "groom_unreviewed", "landing"]
    assert "_tick_next" not in st
