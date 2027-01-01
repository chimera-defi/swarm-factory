"""What the numbers mean: every maintenance step is timed, no change can be the right answer, and a job taken at once has a wait of 0, not a blank."""
import datetime as dt
import re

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


def test_a_duty_over_sixty_seconds_logs_its_wall_and_cpu(tmp_path, monkeypatch):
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
    assert len(lines) == 1 and re.search(r"\tslow\ttook 61\.0s cpu \d+\.\ds$", lines[0]), lines


def test_a_duty_over_thirty_cpu_seconds_logs_even_when_fast(tmp_path, monkeypatch):
    from swarm import ops_loop
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path); monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "_guard", lambda st, duty, day=None: duty(st))
    monkeypatch.setattr(ops_loop.time, "monotonic", lambda: 0.5)   # wall 0.0 s: far under 60
    def fake_times():
        fake_times.n = getattr(fake_times, "n", 0) + 1
        return (0.0, 0.0, 30.5, 0.0) if fake_times.n % 2 == 0 else (0.0, 0.0, 0.0, 0.0)
    monkeypatch.setattr(ops_loop.os, "times", fake_times)
    ops_loop.guard_duty({}, lambda st: "")
    lines = (tmp_path / "OPS_LOOP.log").read_text().splitlines()
    assert len(lines) == 1 and re.search(r"cpu 30\.5s$", lines[0]), lines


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


def test_an_ask_job_that_answered_in_text_is_not_a_noop(swarm_stack):
    from conftest import lane, point_root
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    brief = "Where should geometry choice sit? See Object3D.html and return the opinion inline.\n"
    logs = {"ask-20261229150531": "The geometry choice belongs in the pose layer, since LOD is per object.\n",
            "ask-20261229142714": "",
            "ask-20261229160000": "The check could not run: Object3D.html is missing.\n"}
    for jid, log in logs.items():
        (stack.root / "out" / f"{jid}.free.log").write_text(log)
        task = {"id": jid, "brief": brief, "cwd": "/w/repo", "opts": {}}
        assert run.build_noop(task, "no-change", f"{jid}.free.log") is (jid != "ask-20261229150531"), jid


def test_status_reads_the_size_the_tidy_step_saved(tmp_path):
    from swarm.core import history
    assert "not measured" in history.saved_work_disk(tmp_path)
    history.save_work_disk(tmp_path)
    assert history.saved_work_disk(tmp_path).startswith("work 0 B (cap 150 GB")


def test_a_quota_event_with_a_rate_limit_line_keeps_the_rate_limit_cause():
    assert T.cause("quota", "", [], "Too many concurrent requests for this model (limit: 4)") == "rate_limit"
    assert T.cause("quota", "", [], "Free usage limit reached") == "rate_limit"
    assert T.cause("quota", "", [], "HTTP 429 Too Many Requests") == "rate_limit"
    assert T.cause("quota", "", [], "HTTP 402 insufficient credit") == "quota"
