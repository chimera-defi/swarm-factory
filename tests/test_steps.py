"""What the numbers mean: every maintenance step is timed, no change can be the right answer, and a job taken at once has a wait of 0, not a blank."""
import datetime as dt

import pytest

from swarm.core import telemetry as T


def test_guarded_steps_are_timed_even_when_they_fail(tmp_path, monkeypatch):
    from swarm import ops_loop
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path); monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "_guard", lambda st, duty, day=None: duty(st))
    def fine(st): return "ran"
    def broken(st): raise RuntimeError("x")
    assert ops_loop.guard_duty({}, fine) == "ran" and not (tmp_path / "telemetry.db").exists()   # no store, no row, no error
    T.connect().close()
    assert ops_loop.guard_duty({}, fine) == "ran"
    with pytest.raises(RuntimeError): ops_loop.guard_duty({}, broken)
    assert {(w, s, n) for w, s, n in T.query("SELECT win, step, n FROM v_step WHERE win='24h'")[1]} == {("24h", "fine", 1), ("24h", "broken", 1)}


def test_a_duty_over_sixty_seconds_logs_its_wall_time(tmp_path, monkeypatch):
    from swarm import ops_loop
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path); monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "_guard", lambda st, duty, day=None: duty(st))
    ticks = iter([0.0, 61.0, 100.0, 100.5])
    monkeypatch.setattr(ops_loop.time, "monotonic", lambda: next(ticks))
    def slow(st): return ""
    def fast(st): return ""
    ops_loop.guard_duty({}, slow)
    ops_loop.guard_duty({}, fast)
    lines = (tmp_path / "OPS_LOOP.log").read_text().splitlines()
    assert len(lines) == 1 and lines[0].endswith("\tslow\ttook 61.0s"), lines


def test_a_job_taken_at_once_waited_zero():
    q = dt.datetime(2026, 12, 24, 18, 7, 30, tzinfo=dt.timezone.utc)
    wait = lambda s: T._valid_wait(q + dt.timedelta(seconds=s), q)
    assert (wait(-30), wait(90), wait(-600), wait(8 * 86400)) == (0, 90, None, None)


def test_an_expected_no_change_is_a_success_and_a_refused_report_has_its_own_cause():
    s = lambda **k: T.success_of("work", "build", True, "no-change", **k)
    assert (s(), s(report=True), s(expected=True)) == (False, True, True)
    scan = lambda **k: T.success_of("work", "scan", True, "no-change", **k)
    assert (scan(), scan(report=True), T.success_of("rv", "scan", True, "no-change", report=True)) == (False, True, False)
    assert T._noop_ok("supply-idea") and T._noop_ok("landprep-x") and not T._noop_ok("sw-fix")
    assert T.cause("fail priv-report-in-diff", "", [], "quota exceeded, no such file") == "priv_report_in_diff"


def test_status_reads_the_size_the_tidy_step_saved(tmp_path):
    from swarm.core import history
    assert "not measured" in history.saved_work_disk(tmp_path)
    history.save_work_disk(tmp_path)
    assert history.saved_work_disk(tmp_path).startswith("work 0 B (cap 150 GB")
