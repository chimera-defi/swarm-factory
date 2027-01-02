"""Per-step timers inside telemetry_tick record seconds per named step."""
import pathlib, sys, types

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from swarm.core import state, telemetry


def _fake_tm(db, sleep=0.0):
    import time, sqlite3
    from swarm.core import task as _task
    con = sqlite3.connect(db); _task.init_schema(con); con.close()
    def slow():
        if sleep: time.sleep(sleep)
    return types.SimpleNamespace(
        db_path=lambda root: db, ingest=lambda: (slow(), 1)[1], observe=lambda: slow(),
        ingest_failures=lambda: (slow(), 0)[1], connect=lambda ro=True: types.SimpleNamespace(close=lambda: None),
        coverage_alarms=lambda con: (slow(), {})[1], failures_report=lambda: "")


def test_per_step_timers_record_the_named_steps(tmp_path):
    import time
    db = tmp_path / "telemetry.db"
    tm = _fake_tm(db, sleep=0.01)
    env = types.SimpleNamespace(DRY=False, ROOT=tmp_path, sr=telemetry, tele=lambda: tm,
                                flag=lambda st, text: None,
                                scorecard=types.SimpleNamespace(write_stats=lambda root: None))
    st = {"scorecard": time.time(), "failures_ts": time.time()}
    out = state.telemetry_tick(st, env=env)
    steps = st["telemetry_steps"]
    for name in ("ingest", "observe", "ingest_failures", "close_gone", "coverage_alarms"):
        assert name in steps, steps
        assert steps[name] >= 0.005, (name, steps)
    assert "scorecard" not in steps and "reports" not in steps, steps   # the 6 h scorecard path was skipped
    assert "ingest=" in out and "coverage_alarms=" in out, out


def test_per_step_timers_cover_the_slow_scorecard_and_reports_path(tmp_path):
    db = tmp_path / "telemetry.db"
    tm = _fake_tm(db)
    env = types.SimpleNamespace(DRY=False, ROOT=tmp_path, sr=telemetry, tele=lambda: tm,
                                flag=lambda st, text: None,
                                scorecard=types.SimpleNamespace(
                                    write_stats=lambda root: None, run=lambda **k: "scorecard-line"),
                                reports=types.SimpleNamespace(run=lambda **k: "reports-line"))
    st = {}
    out = state.telemetry_tick(st, env=env)
    steps = st["telemetry_steps"]
    for name in ("ingest", "observe", "ingest_failures", "close_gone", "coverage_alarms", "scorecard", "reports"):
        assert name in steps, (name, steps)
    assert "scorecard-line" in out and "reports-line" in out and "reports=" in out, out
