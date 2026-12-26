"""A stuck git call in worker or hamster is cut off by a timeout instead of blocking the caller."""
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from swarm.boxes import hamster
from swarm.core import worker


def hanging_git(tmp_path, monkeypatch, seconds=2):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "git"
    script.write_text(f"#!/bin/sh\nexec sleep {seconds}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))


def test_worker_git_times_out_and_keeps_none_on_failure(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    assert worker.git(tmp_path, "status") is None
    assert time.monotonic() - t0 < 1.5


def test_hamster_git_times_out_and_keeps_empty_on_failure(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(hamster, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    assert hamster.git(tmp_path, "status") == ""
    assert time.monotonic() - t0 < 1.5


def test_hamster_internal_git_times_out_with_nonzero_result(tmp_path, monkeypatch):
    hanging_git(tmp_path, monkeypatch)
    monkeypatch.setattr(hamster, "GIT_TIMEOUT", 0.2, raising=False)
    t0 = time.monotonic()
    r = hamster._git(tmp_path, "status")
    assert r.returncode != 0 and isinstance(r.stdout, str)
    assert time.monotonic() - t0 < 1.5
