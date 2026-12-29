"""Trace test helpers shared by tests/test_trace_*_1228.py: a fresh telemetry db under tmp_path with routing pointed at it."""
import json

import pytest

from swarm.core import telemetry as T


def mkdb(tmp_path, monkeypatch):
    """A fresh telemetry db under tmp_path with routing pointed at it; the caller closes the connection."""
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return T.connect(), tmp_path


@pytest.fixture
def trace_db(tmp_path, monkeypatch):
    con, root = mkdb(tmp_path, monkeypatch)
    try:
        yield con, root
    finally:
        con.close()
