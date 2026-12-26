"""The moved readiness module (swarm.core.landing.ready) and its flat land_ready shim: verdicts,
the reaper hook. No live state, git or network.

land_ready (the flat shim) and swarm.core.landing.ready are imported lazily inside the tests.
"""
import json
import pathlib
import subprocess
import sys
import textwrap

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _ready():
    from swarm.core.landing import ready
    return ready


def test_parse_verdict_and_review_outcome():
    ready = _ready()
    assert ready.parse_verdict("VERDICT: land") == "land"
    assert ready.parse_verdict("VERDICT: fix first") == "drop"   # fix is a drop for the lander
    assert ready.parse_verdict("nothing here") is None           # unreadable is no verdict
    assert ready.review_outcome("VERDICT: drop")[0] == "drop"
    assert ready.review_outcome("VERDICT: fix")[0] == "drop"
    assert ready.review_outcome("VERDICT: land")[0] == "land"


def test_wants_fix_is_not_a_drop():
    ready = _ready()
    assert ready.wants_fix("VERDICT: needs changes before land") is True
    assert ready.wants_fix("VERDICT: drop - reject this branch") is False


def test_final_message_reads_after_the_last_colour_code():
    assert _ready().final_message("tool output\x1b[0mthe answer") == "the answer"


def test_train_states_ignores_non_object_rows(tmp_path):
    ready = _ready()
    assert ready.train_states(tmp_path) == {}
    (tmp_path / "train.json").write_text(json.dumps({"branches": {"lane/a-swarm": {"state": "merged"}, "lane/b-swarm": "bad"}}))
    assert ready.train_states(tmp_path) == {"lane/a-swarm": "merged"}
    (tmp_path / "train.json").write_text("not json")
    assert ready.train_states(tmp_path) == {}


def test_dropped_branches_reads_the_tsv(tmp_path):
    (tmp_path / "dropped.tsv").write_text("lane/old-swarm\tsome reason\n# comment\n-\n")
    assert _ready().dropped_branches(tmp_path) == {"lane/old-swarm"}


def test_verdict_counts_only_ok_attempts(tmp_path):
    ready = _ready()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-a.ok.log").write_text("VERDICT: land\n")
    (tmp_path / "STATUS.tsv").write_text("12:00Z\tok\trv-a\tok\tcommits=1\t2026-12-23T12:00Z\n")
    ready._STATES.clear()
    assert ready.verdict("rv", "a", root=tmp_path) == "land"
    (tmp_path / "out" / "rv-b.ok.log").write_text("VERDICT: land\n")
    (tmp_path / "STATUS.tsv").write_text("12:01Z\tok\trv-b\tfail\tboom\t2026-12-23T12:01Z\n")
    ready._STATES.clear()
    assert ready.verdict("rv", "b", root=tmp_path) == "none"   # a failed attempt's log is not a verdict


def test_a_verdict_far_above_the_end_of_a_long_log_still_counts(tmp_path):
    ready = _ready()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-long.a.log").write_text("VERDICT: drop\n" + "tool output\n" * 20000)   # more than the 128 KB tail
    assert ready.verdict("rv", "long", root=tmp_path) == "drop"


def test_reap_calls_the_tidy_hook_and_survives_its_failure(tmp_path, monkeypatch):
    ready = _ready()
    calls = []
    monkeypatch.setattr(ready, "_TIDY_REAP", lambda repo, branches, **k: calls.append((repo, branches, k)) or 1 / 0)
    ready._reap(tmp_path, "/repo", "lane/a-swarm")
    assert calls == [("/repo", ["lane/a-swarm"], {"root": tmp_path})]


def test_the_flat_module_forwards_writes_and_sets_the_hook():
    """A fresh interpreter: a write on land_ready reaches the moved code, and the reaper hook is set."""
    code = textwrap.dedent("""
        import land_ready
        from swarm.core.landing import ready
        land_ready.ROOT = "/tmp/ready-root-x"
        land_ready.LANDED = {"lane/one-swarm"}
        assert (ready.ROOT, ready.LANDED) == ("/tmp/ready-root-x", {"lane/one-swarm"})
        assert ready._TIDY_REAP.__module__ == "land_ready" and callable(land_ready.post_bus)
    """)
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_post_bus_result_carries_the_message_id(tmp_path, monkeypatch):
    import land_ready
    bus = tmp_path / "bin" / "coordination_bus_cli.py"
    monkeypatch.setattr(land_ready, "BUS", bus)
    monkeypatch.setattr(land_ready.recipient, "run_notice",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout='{"message_id":"msg-1"}', stderr=""))
    res = land_ready.post_bus("summary", "key", to="alice", sender="swarm")
    assert res.returncode == 0 and json.loads(res.stdout)["message_id"] == "msg-1"


def test_listing_and_starting_cache_invalidation(tmp_path):
    """listing() refreshes when a directory's mtime moves, and _ordered caches all 5 review dirs."""
    import os
    import time
    ready = _ready()
    d = tmp_path / "out"
    d.mkdir()
    (d / "rv-a.log").write_text("a")
    (d / "rv-b.log").write_text("b")
    (d / "other.log").write_text("x")
    old = time.time() - 5
    os.utime(d, (old, old))
    ready._LISTS.pop(str(d), None)
    try:
        names = ready.listing(d)
        assert names == frozenset({"rv-a.log", "rv-b.log", "other.log"})
        assert str(d) in ready._LISTS
        assert list(ready.starting(names, "rv-")) == ["rv-a.log", "rv-b.log"]
        (d / "rv-c.log").write_text("c")
        fresh = ready.listing(d)
        assert "rv-c.log" in fresh
        assert list(ready.starting(fresh, "rv-")) == ["rv-a.log", "rv-b.log", "rv-c.log"]
        ready._ordered.cache_clear()
        for i in range(5):
            ready._ordered(frozenset({f"d{i}-a", f"d{i}-b"}))
        assert ready._ordered.cache_info().currsize == 5
    finally:
        ready._LISTS.pop(str(d), None)


def test_a_review_that_could_not_see_the_commit_is_no_verdict():
    """A box without the reviewed commit says "drop"; that must be reviewed again, not dropped."""
    from swarm.core.landing import ready
    assert ready.review_outcome("VERDICT: drop - endpoint cb47b81 does not exist\n")[0] is None
    assert ready.review_outcome("VERDICT: drop - main already has this change\n")[0] == "drop"


@pytest.mark.parametrize("text,want", [
    ("VERDICT: do not land", "drop"), ("Verdict: FIX before land.", "drop"), ("VERDICT: land only if tests pass", "drop"),
    ("VERDICT: cannot land", "drop"), ("VERDICT: land\nVERDICT: fix first", "drop"), ("VERDICT: REQUEST CHANGES before it can land", "drop"),
    ("VERDICT: LAND AFTER FIX", "drop"), ("VERDICT: **land after the fixes** below", "drop"),
    ("VERDICT: LAND AFTER FIX — the additive secret rules still ship a private key file, which is a must-fix leak.", "drop"),
    ("VERDICT: land after fixes. Real defects fixed in `a33194161`", "land"), ("VERDICT: land — after the fixes on this branch", "land"),
    ("VERDICT: land after rebase - main has half of it", "land"),   # the train rebases
    ("VERDICT: land | drop", None), ("x = 'verdict: land'", None),
    ("VERDICT: safe to land", "land"), ("**VERDICT:** land", "land"), ("VERDICT: land - no changes requested", "land")])
def test_only_an_unconditional_land_verdict_merges(text, want):
    assert _ready().parse_verdict(text) == want


def test_a_desks_arm_verdict_is_recorded_as_given(tmp_path):
    ready = _ready()
    assert ready.parse_verdict("Verdict: NOT ARM-OK\n") == "NOT ARM-OK"
    assert ready.parse_verdict("**NOT ARM-OK.** Report committed at 225ff2f\n") == "NOT ARM-OK"
    assert ready.parse_verdict("VERDICT: land | drop\n") is None
    for v in ("land", "drop"):   # prose after the verdict never replaces it
        assert ready.parse_verdict(f"VERDICT: {v}\nARM-OK is the desk's word for it.\n") == v
    for yes in ("ARM-OK", "VERDICT: land"):   # a later no takes back a yes; prose about the yes never undoes a no
        assert ready.parse_verdict(f"{yes}\n**NOT ARM-OK.**\nARM-OK needs a clean run.\n") == "NOT ARM-OK"
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-kes.a.log").write_text("**NOT ARM-OK.** Report committed.\n")
    ready._STATES.clear()
    assert ready.verdict("rv", "kes", root=tmp_path) == "NOT ARM-OK"
