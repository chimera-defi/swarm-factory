"""The hourly job-server reading duty is always: a budget-starved tick still takes it."""
from swarm import ops_loop


def _duty(name, calls, slow=False):
    def f(st, day=None):
        calls.append(name)
        return f"{name} done"
    f.__name__ = name
    return f


def test_quota_probe_tick_is_always():
    assert "quota_probe_tick" in ops_loop.TICK_ALWAYS


def test_a_budget_starved_tick_still_runs_quota_probe_tick(monkeypatch):
    calls, clock = [], [0.0]
    ds = [_duty("pulse_snapshot", calls), _duty("quota_probe_tick", calls)]
    monkeypatch.setattr(ops_loop, "time", type("T", (), {"monotonic": staticmethod(lambda: clock[0]), "strftime": staticmethod(__import__("time").strftime), "gmtime": staticmethod(__import__("time").gmtime)}))

    def guard(st, duty, day=None):
        clock[0] += 10.0   # the always duties alone pass the budget
        return duty(st, day)

    monkeypatch.setattr(ops_loop, "guard_duty", guard)
    monkeypatch.setattr(ops_loop, "log_line", lambda duty, text: None)
    monkeypatch.setattr(ops_loop, "put", lambda *a: None)
    ops_loop.run_duties({}, ds=ds, budget=5.0)
    assert calls == ["pulse_snapshot", "quota_probe_tick"], calls

def test_the_job_server_reading_does_not_wait_for_the_slow_pulse_refresh(configure):
    configure({"ops.addons": ["operator", "feedback"]})
    names = [d.__name__ for d in ops_loop.duties()]
    assert names.index("quota_probe_tick") < names.index("pulse_snapshot"), names
    assert names.index("quota_probe_tick") < names.index("telemetry_tick"), names
