"""Wave A4 cutover: routing.py and ops_loop.py delegate their duplicated helpers to swarm.core.

privacy.secret_value now calls swarm.core.secrets.file_value (an exact former duplicate); the
ops_loop dead wrappers quota_used_pct / tidy_dirty are gone and its internal _fixf_iso reuses
insight_since. Run: python3 -m pytest tests/test_ops_routing_cutover.py -q"""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from conftest import isolate, lane  # noqa: E402

FIX = isolate({"free": lane(gateway="test")})

from swarm.core import config as routing, privacy  # noqa: E402
from swarm import ops_loop  # noqa: E402

sys.path.insert(0, str(REPO / "src"))
import swarm.core.secrets as secrets  # noqa: E402
from swarm.core import telemetry, telemetry_parse  # noqa: E402


def test_routing_delegates_secret_value_to_core():
    assert privacy._secrets is secrets
    samples = ["sk-raw-token==", "W1_NAME=sk-named\n", "W1_EMPTY=\n", "  quoted \"'sk-q'\"  ", ""]
    for text in samples:
        assert privacy.secret_value(text) == secrets.file_value(text)


def test_secret_value_keeps_padding_and_unwraps_named():
    assert privacy.secret_value("sk-raw-token==") == "sk-raw-token=="
    assert privacy.secret_value("W1_NAME=sk-named") == "sk-named"
    assert privacy.secret_value("W1_EMPTY=") == ""


def test_routing_load_and_atomic_save_round_trip():
    cfg = routing.load()
    assert "free" in cfg["lanes"]

    def bump(r):
        r["schedule"]["total"] = 7

    routing.save_routing(bump, FIX / "routing.json")
    assert routing.load(FIX / "routing.json")["schedule"]["total"] == 7
    assert list(FIX.glob("routing.bak-*")), "atomic save must keep a backup"


def test_ops_loop_dead_wrappers_are_gone():
    assert not hasattr(ops_loop, "quota_used_pct")
    assert not hasattr(ops_loop, "tidy_dirty")


def test_ops_loop_fixf_iso_reuses_insight_since():
    assert ops_loop._fixf_iso(1_000_000.0, 24) == ops_loop.insight_since(1_000_000.0, 24)


def test_routing_read_and_git_cache(tmp_path):
    import os

    p = tmp_path / "f.txt"
    p.write_text("one")
    assert routing.read_cached(p) == "one"
    p.write_text("two")
    os.utime(p, (1, 1))
    assert routing.read_cached(p) == "two", "a rewritten file must not come from the cache"
    assert routing.read_cached(tmp_path / "missing", "dflt") == "dflt"

    calls = []
    def call():
        calls.append(1)
        return 0, "x"

    assert routing.git_cached("t", tmp_path, ("status", "--short"), call) == (0, "x")
    assert routing.git_cached("t", tmp_path, ("status", "--short"), call) == (0, "x") and len(calls) == 1, calls
    routing.git_clear_if_write(["git", "-C", str(tmp_path), "commit", "-m", "x"])
    assert routing.git_cached("t", tmp_path, ("status", "--short"), call) == (0, "x") and len(calls) == 2, calls
    assert routing.git_writes(["git", "branch", "-D", "gone"]) and not routing.git_writes(["git", "status"])


@pytest.mark.parametrize("flat, owner, name", [(telemetry, telemetry_parse, "ROOT"), (telemetry, telemetry_parse, "time")])
def test_patch_reaches_owner_and_is_undone(flat, owner, name):
    """Flat modules forward patches to the package code that moved out of them."""
    real, fake = getattr(owner, name), object()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(flat, name, fake)
        assert getattr(owner, name) is fake and getattr(flat, name) is fake
    assert getattr(owner, name) is real and getattr(flat, name) is real
