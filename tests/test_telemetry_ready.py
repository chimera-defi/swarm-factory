"""ready(): a report read leaves a newer ledger row to the ops tick while the last ingest is fresh, and takes it in once that ingest is stale."""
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


def test_a_fresh_ingest_leaves_a_newer_ledger_row_to_the_ops_tick(tmp_path, monkeypatch, capsys):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    stamp.write_text("90.0")
    os.utime(stamp, (now - 60, now - 60))
    sr.status_file(tmp_path).write_text("broken\n")
    os.utime(sr.status_file(tmp_path), (now, now))
    T.ready()
    assert calls == [], "a recent ingest is not repeated just because the ledger moved; the ops tick takes it in"
    assert "1 min old" in capsys.readouterr().err, "the skip names the data's age"


def test_a_cheap_ingest_is_repeated_however_recent(tmp_path, monkeypatch):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    stamp.write_text("0.4")
    os.utime(stamp, (now - 60, now - 60))
    sr.status_file(tmp_path).write_text("broken\n")
    os.utime(sr.status_file(tmp_path), (now, now))
    T.ready()
    assert calls == ["ingest", "failures"]


def test_a_stale_ingest_is_repeated_for_a_newer_ledger_row(tmp_path, monkeypatch):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    old = now - T.FRESH_INGEST_S - 60
    os.utime(stamp, (old, old))
    sr.status_file(tmp_path).write_text("broken\n")
    os.utime(sr.status_file(tmp_path), (now, now))
    T.ready()
    assert calls == ["ingest", "failures"], "an old ingest must be repeated when the ledger moved"


def test_no_new_status_since_last_ingest_is_not_reread(tmp_path, monkeypatch):
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    sr.status_file(tmp_path).write_text("hello\n")
    os.utime(sr.status_file(tmp_path), (now - 5, now - 5))
    os.utime(stamp, (now, now))
    T.ready()
    assert calls == []


def test_a_second_reader_does_not_ingest_while_the_lock_is_held(tmp_path, monkeypatch):
    import fcntl
    calls = []
    stamp = _setup(monkeypatch, tmp_path, calls)
    now = time.time()
    old = now - T.FRESH_INGEST_S - 60
    os.utime(stamp, (old, old))
    sr.status_file(tmp_path).write_text("broken\n")
    os.utime(sr.status_file(tmp_path), (now, now))
    lock = open(tmp_path / T._ingest.LOCK, "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        began = time.monotonic()
        T.ready()
        assert calls == [] and time.monotonic() - began < 0.5, "a reader skips ingest while another holds the lock"
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    T.ready()
    assert calls == ["ingest", "failures"], "once the lock is free the reader ingests as before"
