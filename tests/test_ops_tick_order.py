# merged from test_ops_refresh_order_1229.py
"""The tick's telemetry and PULSE refreshes run before the slow grooming/landing/tidy/drops steps."""
def test_refresh_duties_run_before_the_slow_steps(configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    names = [d.__name__ for d in ops_loop.duties()]
    for fast in ("telemetry_tick", "pulse_snapshot", "digest"):
        assert fast in names, (fast, names)
    for fast in ("telemetry_tick", "pulse_snapshot", "digest"):
        for slow in ("groom_unreviewed", "landing", "tidy", "drops_neverland"):
            assert names.index(fast) < names.index(slow), (fast, slow, names)

def test_the_fast_pulse_refreshes_do_not_wait_for_telemetry_tick(configure):
    from swarm import ops_loop
    configure({"ops.addons": ["operator", "feedback"]})
    names = [d.__name__ for d in ops_loop.duties()]
    for fast in ("status_snap", "pulse_snapshot"):
        assert names.index(fast) < names.index("telemetry_tick"), (fast, names)
    assert names.index("status_snap") < names.index("pulse_snapshot"), names

# merged from test_ops_tick_budget_1229.py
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
