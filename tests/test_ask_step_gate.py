import os
from types import SimpleNamespace
from swarm.core import queue, settings

def env_with(rows, ledger_files=None):
    root = __import__("pathlib").Path("/tmp/gateroot")
    return SimpleNamespace(ROOT=root, LEDGER=__import__("pathlib").Path("/tmp/gateledger"),
                           sw=SimpleNamespace(status_rows=lambda hours: rows))

def test_noop_last_attempt_blocks_unchanged_row(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    rows = [["2026-12-25T10:00Z", "free", "fx-731-recap-1226", "noop", "no-change"]]
    env = env_with(rows)
    env.LEDGER = tmp_path / "ledger"; (env.LEDGER).mkdir()
    why = queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env)
    assert why and "noop" in why, why
    (env.LEDGER / "ASKS.md").write_text("x")
    import time; time.sleep(0.01)
    os.utime(env.LEDGER / "ASKS.md", (__import__("time").time() + 100,)*2)
    assert queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env) == ""

def test_other_owner_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    env = env_with([])
    why = queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-lander | - | OPEN | ev | next", env=env)
    assert why and "desk-lander" in why, why
    assert queue.ask_step_blocked("731", "731 | 2026-12-25 | recap | desk-coord | - | OPEN | ev | next", env=env) == ""

def test_owner_is_cell_3_not_owed_by(monkeypatch):
    # ASKS.md columns: id | date | words | owner | owed-by | state | evidence | next check
    monkeypatch.setenv("CRSS_SESSION", "desk-coord")
    line = "731 | 2026-12-25 | recap | desk-coord | desk-lander | OPEN | ev | next"
    assert queue.ask_step_blocked("731", line, env=env_with([])) == ""
