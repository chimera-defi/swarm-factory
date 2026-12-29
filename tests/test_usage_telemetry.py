"""Recording command and duty step usage: daily totals that survive a locked database without delaying the command."""
import pathlib
import sqlite3
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry as T


@pytest.fixture
def isolated_root(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text('{"lanes": {}}')
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return tmp_path


def test_usage_counts_add_up_over_two_runs(isolated_root):
    T.connect().close()
    T.record_usage("command", "status", 1.25, False)
    T.record_usage("command", "status", 2.75, True)
    T.record_usage("duty", "health", 3.0, False)
    con = T.connect(ro=True)
    try:
        day = con.execute("SELECT day FROM command_usage LIMIT 1").fetchone()[0]
        assert con.execute("SELECT runs, seconds, failures FROM command_usage WHERE day=? AND kind='command' AND verb='status'", (day,)).fetchone() == (2, 4.0, 1)
        assert con.execute("SELECT runs, seconds, failures FROM command_usage WHERE day=? AND kind='duty' AND verb='health'", (day,)).fetchone() == (1, 3.0, 0)
    finally:
        con.close()
    assert [r[:2] for r in T.usage_rows()] == [("command", "status"), ("duty", "health")]


def test_locked_database_is_skipped_at_once(isolated_root):
    T.connect().close()
    lock = sqlite3.connect(isolated_root / "telemetry.db")
    lock.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        T.record_usage("command", "status", 1.0, False)
        assert time.monotonic() - started < 0.5
    finally:
        lock.rollback(); lock.close()
    con = T.connect(ro=True)
    try:
        assert con.execute("SELECT count(*) FROM command_usage").fetchone()[0] == 0
    finally:
        con.close()


def test_a_locked_database_does_not_break_a_command(isolated_root, monkeypatch):
    T.connect().close()
    from swarm import cli
    lock = sqlite3.connect(isolated_root / "telemetry.db")
    lock.execute("BEGIN EXCLUSIVE")
    try:
        monkeypatch.setattr(sys, "argv", ["swarm", "stats", "--usage"])
        started = time.monotonic()
        cli.main()
        assert time.monotonic() - started < 2
    finally:
        lock.rollback(); lock.close()


def test_a_mistyped_word_is_not_stored(isolated_root, monkeypatch):
    T.connect().close()
    from swarm import cli
    monkeypatch.setattr(sys, "argv", ["swarm", "/srv/someone/secret-name.md"])
    with pytest.raises(SystemExit): cli.main()
    assert [tuple(r) for r in T.usage_rows()][0][:3] == ("command", "other", 1)


def test_a_failing_duty_counts_as_failed(monkeypatch):
    from swarm import ops_loop
    seen = []
    monkeypatch.setattr(T, "record_usage", lambda kind, verb, took, failed: seen.append((kind, verb, failed)))
    monkeypatch.setattr(T, "log_step", lambda *a: None)
    monkeypatch.setitem(vars(ops_loop), "DRY", False)
    def bad(st, day):
        st["errkeys"] = {"boom ValueError x.py:1": {"date": "", "streak": 1}}
    monkeypatch.setitem(vars(ops_loop), "_guard", lambda st, duty, day=None: bad(st, day) if duty.__name__ == "boom" else "ok")
    def boom(st): pass
    def fine(st): pass
    ops_loop.guard_duty({}, boom); ops_loop.guard_duty({}, fine)
    assert seen == [("duty", "boom", True), ("duty", "fine", False)]


def test_a_raising_guard_counts_as_failed_and_malformed_state_never_raises(monkeypatch):
    from swarm import ops_loop
    seen = []
    monkeypatch.setattr(T, "record_usage", lambda kind, verb, took, failed: seen.append((kind, verb, failed)))
    monkeypatch.setattr(T, "log_step", lambda *a: None)
    monkeypatch.setitem(vars(ops_loop), "DRY", False)
    def boom(st, duty, day=None): raise RuntimeError("guard broke")
    monkeypatch.setitem(vars(ops_loop), "_guard", boom)
    with pytest.raises(RuntimeError): ops_loop.guard_duty({}, lambda st: None)
    assert seen == [("duty", "<lambda>", True)]
    monkeypatch.setitem(vars(ops_loop), "_guard", lambda st, duty, day=None: "ok")
    assert ops_loop.guard_duty({"errkeys": {"bad TypeError x.py:1": "not a dict"}}, lambda st: None) == "ok"
    assert seen[-1] == ("duty", "<lambda>", False)


def test_a_known_verb_is_recorded_and_a_traceback_has_no_extra_cli_frame(isolated_root, monkeypatch):
    import traceback
    T.connect().close()
    from swarm import cli
    monkeypatch.setattr(sys, "argv", ["swarm", "status"])
    monkeypatch.setattr(cli, "_main", lambda: None)
    cli.main()
    assert [tuple(r) for r in T.usage_rows()][0][:4] == ("command", "status", 1, 0)
    def boom(): raise ValueError("boom")
    monkeypatch.setattr(cli, "_main", boom)
    with pytest.raises(ValueError) as e:
        cli.main()
    assert [f.name for f in traceback.extract_tb(e.value.__traceback__)] == ["test_a_known_verb_is_recorded_and_a_traceback_has_no_extra_cli_frame", "main", "boom"]

def test_help_screens_are_not_recorded(isolated_root, monkeypatch):
    T.connect().close()
    from swarm import cli
    seen = []
    monkeypatch.setattr(cli, "_own_command", lambda *a: None)
    monkeypatch.setattr(cli, "_main", lambda: None)
    monkeypatch.setattr(T, "record_usage", lambda *a: seen.append(a))
    for argv in (["swarm", "--help"], ["swarm", "-h"], ["swarm", "help"], ["swarm", "status", "--help"]):
        monkeypatch.setattr(sys, "argv", argv)
        cli.main()
    monkeypatch.setattr(sys, "argv", ["swarm", "status"])
    cli.main()
    assert len(seen) == 1 and seen[0][1] == "status"
