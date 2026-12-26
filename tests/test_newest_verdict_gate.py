"""A branch whose newest review verdict is drop or fix is not READY, even when an older review said land."""
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _ready():
    from swarm.core.landing import ready
    return ready


def _log(root, name, text, mtime):
    p = root / "out" / name
    p.write_text(text)
    os.utime(p, (mtime, mtime))


def test_a_newer_drop_outranks_an_older_land(tmp_path):
    ready = _ready()
    (tmp_path / "out").mkdir()
    _log(tmp_path, "rv-a.ok.log", "VERDICT: land\n", 1_000_000_000)
    _log(tmp_path, "rv2-a.ok.log", "VERDICT: drop\n", 2_000_000_000)
    assert ready.newest_verdict("a", root=tmp_path) == "drop"


def test_a_fix_verdict_counts_as_drop_and_a_later_land_wins(tmp_path):
    ready = _ready()
    (tmp_path / "out").mkdir()
    _log(tmp_path, "rv-b.ok.log", "VERDICT: fix\n", 1_000_000_000)
    assert ready.newest_verdict("b", root=tmp_path) == "drop"
    _log(tmp_path, "rv2-b.ok.log", "VERDICT: land\n", 2_000_000_000)
    assert ready.newest_verdict("b", root=tmp_path) == "land"


def test_no_verdict_is_empty(tmp_path):
    ready = _ready()
    (tmp_path / "out").mkdir()
    assert ready.newest_verdict("c", root=tmp_path) == ""
