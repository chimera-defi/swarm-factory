# merged from test_held_cause_916.py
"""held/requeued attempts are waits, not unexplained 'other' failures; task writes survive repeated lock contention."""
import datetime as dt
import json
import sqlite3

import pytest

from swarm.core import task
from swarm.core import telemetry as T
from swarm.core import telemetry_ingest as ingest


@pytest.fixture
def root(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return tmp_path


@pytest.mark.parametrize("event,want", [("held", "held"), ("requeued", "requeued")])
def test_held_and_requeued_attempts_are_not_classified_other(root, event, want):
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    o = ingest.outcome("bf-916-held", "fw", event, "-", now, now - dt.timedelta(minutes=5), ["offload failed, needs host"])
    assert o["fail_cause"] == want
    assert o["fail_cause"] != "other"


def test_a_held_attempt_with_tokens_is_ingested_with_its_own_cause(root):
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    lanes = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 1}}
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (root / "done" / "bf-916-held.md").write_text("cwd: /w\nlane: fw\nfix it\n")
    t0 = int((dt.datetime(2026, 12, 20, 11, 5, tzinfo=dt.timezone.utc)).timestamp())
    (root / "out" / "bf-916-held.fw.log").write_text(
        "sandbox agent37 box\npartial work\n"
        f"box-tokens in=100 out=20 cache=5 cr=4 cw=1 reason=3 model=fireworks/x variant=high gen_ms=400 gen_tok=20 t0={t0}\n"
        f"box-resources mem_kb=2048 cpu_s=12.5 t0={t0}\n")
    (root / "STATUS.tsv").write_text(
        "2026-12-20T11:00Z\tfw\tbf-916-held\tstart\n"
        "2026-12-20T11:04Z\tfw\tbf-916-held\toffload failed, needs host\tfail rc=124\n"
        "2026-12-20T11:05Z\tfw\tbf-916-held\theld\t-\t300s\t-\n")
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    assert ingest.ingest(now, lanes, db=root / "none.db") == 1
    con = T.connect(path=root / "telemetry.db", ro=True)
    try:
        assert con.execute("SELECT ok, fail_cause FROM jobs WHERE job='bf-916-held'").fetchall() == [(0, "held")]
    finally:
        con.close()


def test_task_write_survives_repeated_database_locks(tmp_path, monkeypatch):
    original = task._write
    calls = []

    def flaky_write(db_path, statements):
        calls.append("write")
        if len(calls) <= 3:
            raise sqlite3.OperationalError("database is locked")
        return original(db_path, statements)

    monkeypatch.setattr(task, "_write", flaky_write)
    monkeypatch.setattr(task.time, "sleep", lambda _s: None)
    assert task.open_task(tmp_path / "telemetry.db", "job-1", project="repo") is True
    assert calls == ["write"] * 4
