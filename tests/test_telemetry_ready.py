"""ready(): a report read takes in a job that finished after the last ingest, even when that ingest was just now."""
import os
import sys
import pathlib
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry as T
from swarm.core import history as sr


def _setup(monkeypatch, root, calls):
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T, "installed", lambda: True)
    monkeypatch.setattr(T._ingest, "ingest", lambda *a, **k: calls.append("ingest"))
    monkeypatch.setattr(T._ingest, "ingest_failures", lambda *a, **k: calls.append("failures"))
    (root / "telemetry.db").write_bytes(b"")
    (root / T._ingest.STAMP).write_text("0.1")
    return root / T._ingest.STAMP


def test_status_written_after_a_fresh_ingest_is_taken_in(tmp_path, monkeypatch):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    os.utime(stamp, (now - 1, now - 1))
    sr.status_file(tmp_path).write_text("broken\n")
    os.utime(sr.status_file(tmp_path), (now, now))
    T.ready()
    assert calls == ["ingest", "failures"], "a job that finished after the last ingest must not wait for the next tick"


def test_no_new_status_since_last_ingest_is_not_reread(tmp_path, monkeypatch):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    sr.status_file(tmp_path).write_text("hello\n")
    os.utime(sr.status_file(tmp_path), (now - 5, now - 5))
    os.utime(stamp, (now, now))
    T.ready()
    assert calls == []
