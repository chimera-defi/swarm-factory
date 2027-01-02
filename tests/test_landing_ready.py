"""The moved readiness module (swarm.core.landing.ready) and its hook: verdicts,
the reaper hook. No live state, git or network.

swarm.core.landing.ready is imported lazily inside the tests.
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
    assert ready.review_outcome("VERDICT: do not land\n> VERDICT: land")[0] == "drop"   # a quote never overrides the reviewer
    assert ready.review_outcome("> VERDICT: land")[0] == "land"   # some models quote their only verdict line


def test_a_verdict_in_tool_output_is_never_the_workers_verdict():
    ready = _ready()
    old_report = (
        "\x1b[0m$ \x1b[0mgit show main:research/review_rv-pp-gaps-0325.md | head -20; ls research | grep -i review\n"
        "# Independent review: lane/pp-gaps-0325-swarm\n"
        "VERDICT: hold — remove the false top2_guard allowance, then re-review.\n"
        "reviews_1223\nshortfund_review_1222.md\n\x1b[0m\n"
        "\x1b[0m← \x1b[0mWrite research/review_rv-916d-perp-1229-swarm.md\n"
        "Wrote file successfully.\n\x1b[0m\n"
        "\x1b[0m$ \x1b[0mgit add -f research/review_rv-916d-perp-1229-swarm.md && git commit -q -m 'already on main'\n"
        "3abb6c76 review: af45fcae fb7e1759 2f8f5a47 already on main\n\x1b[0m\n"
    )
    log = old_report + "Verdict: all three already on main.\n\n- af45fcae: **already there**\n- fb7e1759: **already there**\n- 2f8f5a47: **already there**\n"
    assert ready.review_outcome(log) == (None, "")
    assert ready.parse_verdict(log) is None
    assert ready.review_outcome(old_report + "VERDICT: land — already on main.\n")[0] == "land"
    assert ready.review_outcome(old_report + "VERDICT: drop — re-review needed.\n")[0] == "drop"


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


def test_importing_app_sets_the_reaper_hook():
    """A fresh interpreter: ready reads its own ROOT and LANDED, and importing app sets the reaper hook."""
    code = textwrap.dedent("""
        import sys; sys.path.insert(0, "src")
        from swarm.core.landing import ready
        assert ready._TIDY_REAP is None
        from swarm import app
        from swarm.core import notify
        ready.ROOT = "/tmp/ready-root-x"
        ready.LANDED = {"lane/one-swarm"}
        assert (ready.ROOT, ready.LANDED) == ("/tmp/ready-root-x", {"lane/one-swarm"})
        assert ready._TIDY_REAP.__module__ == "swarm.app" and callable(notify.post_bus)
    """)
    r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_post_bus_result_carries_the_message_id(tmp_path, monkeypatch):
    from swarm.core import notify
    bus = tmp_path / "bin" / "bus_cli.py"
    monkeypatch.setattr(notify, "BUS", bus)
    monkeypatch.setattr(notify, "run_notice",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout='{"message_id":"msg-1"}', stderr=""))
    res = notify.post_bus("summary", "key", to="alice", sender="swarm")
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
    ("VERDICT: drop, reason", "drop"), ("VERDICT: land, reason", "land"),
    ("VERDICT: do not land", "drop"), ("Verdict: FIX before land.", "drop"), ("VERDICT: land only if tests pass", "drop"),
    ("VERDICT: cannot land", "drop"), ("VERDICT: land\nVERDICT: fix first", "drop"), ("VERDICT: REQUEST CHANGES before it can land", "drop"),
    ("VERDICT: LAND AFTER FIX", "drop"), ("VERDICT: **land after the fixes** below", "drop"),
    ("VERDICT: LAND AFTER FIX — the additive secret rules still ship a private key file, which is a must-fix leak.", "drop"),
    ("VERDICT: land after fixes. Real defects fixed in `a33194161`", "land"), ("VERDICT: land — after the fixes on this branch", "land"),
    ("VERDICT: land after rebase - main has half of it", "land"),   # the train rebases
    ("VERDICT: land | drop", None), ("x = 'verdict: land'", None),
    ("VERDICT: safe to land", "land"), ("**VERDICT:** land", "land"), ("VERDICT: land - no changes requested", "land"),
    ("VERDICT:\nland", "land"), ("VERDICT: approve to land — fine", "land"), ("VERDICT: **land** — reviewed and tested", "land"),
    ("VERDICT: **land | drop**", None), ("VERDICT: land — no requested changes", "land"),
    ("VERDICT: land — no changes requested, but needs work", "drop")])
def test_only_an_unconditional_land_verdict_merges(text, want):
    assert _ready().parse_verdict(text) == want


def test_an_installations_own_verdict_word_is_recorded_as_given(tmp_path, monkeypatch):
    from swarm.core import settings
    ready = _ready()
    assert ready.parse_verdict("SHIP-OK\n") is None
    monkeypatch.setitem(settings.SETTINGS, "landing.verdict_words", (["ship-ok"], ""))
    assert ready.parse_verdict("Verdict: NOT SHIP-OK\n") == "NOT SHIP-OK"
    assert ready.parse_verdict("**NOT SHIP-OK.** Report committed at 225ff2f\n") == "NOT SHIP-OK"
    assert ready.parse_verdict("VERDICT: land | drop\n") is None
    for v in ("land", "drop"):   # prose after the verdict never replaces it
        assert ready.parse_verdict(f"VERDICT: {v}\nSHIP-OK is the team's word for it.\n") == v
    for yes in ("SHIP-OK", "VERDICT: land"):   # a later no takes back a yes; prose about the yes never undoes a no
        assert ready.parse_verdict(f"{yes}\n**NOT SHIP-OK.**\nSHIP-OK needs a clean run.\n") == "NOT SHIP-OK"
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-desk.a.log").write_text("**NOT SHIP-OK.** Report committed.\n")
    ready._STATES.clear()
    assert ready.verdict("rv", "desk", root=tmp_path) == "NOT SHIP-OK"


def test_second_approval_on_an_old_commit_does_not_make_a_changed_branch_ready(tmp_path, monkeypatch):
    """With review.count == 2 a changed branch needs both rv and rv2 on the current tip, not one plus an old approval."""
    from conftest import git, mkrepo
    repo, root = mkrepo(tmp_path / "repo"), tmp_path / "root"
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"):
        (root / d).mkdir(parents=True)
    git(repo, "checkout", "-q", "-b", "lane/a-1-swarm", "main")
    (repo / "f").write_text("1\n")
    git(repo, "add", "f")
    git(repo, "commit", "-qm", "old work")
    git(repo, "checkout", "-q", "main")
    wt = root / "work" / "a-1"
    git(repo, "worktree", "add", "-q", str(wt), "lane/a-1-swarm")
    old = git(repo, "rev-parse", "lane/a-1-swarm").strip()

    def review(rid, sha, verdict="land"):
        (root / "done" / f"{rid}.md").write_text(f"cwd: {repo}\nlane: any\ncommit: {sha}\nReview.\n")
        (root / "out" / f"{rid}.x.log").write_text(f"VERDICT: {verdict}\n")

    review("rv-a-1", old)
    review("rv2-a-1", old)
    (root / "STATUS.tsv").write_text("12:00Z\tx\ta-1\tok\tcommits=1\t2026-12-23T12:00Z\n")
    ready = _ready()
    monkeypatch.setattr(ready, "ROOT", root)
    monkeypatch.setattr(ready, "LANDED", set())
    monkeypatch.setattr(ready.config, "review_rule", lambda: (True, False))
    monkeypatch.setattr(ready.config, "unowned", lambda: set())

    def row():
        return next(r for r in ready.rows([str(repo)]) if r[1] == "lane/a-1-swarm")

    assert row()[5] == "READY"
    (wt / "f").write_text("2\n")
    git(wt, "add", "f")
    git(wt, "commit", "-qm", "new work")
    new = git(repo, "rev-parse", "lane/a-1-swarm").strip()
    review("rv-a-1-rq", new)
    got = row()
    assert got[5] == "" and got[6] == ready.ONE_OF_TWO, got
    review("rv2-a-1-rq", new)
    assert row()[5] == "READY", row()


def test_a_review_waiting_in_a_batch_is_not_queued_again(tmp_path, monkeypatch):
    """A review waiting inside a batch is not queued again."""
    from swarm.app import runner
    run = runner()
    for d in ("queue", "taken", "done", "out"):
        (tmp_path / d).mkdir()
    for k in ("QUEUE", "TAKEN", "DONE", "OUT"):
        monkeypatch.setattr(run, k, tmp_path / k.lower())
    monkeypatch.setattr(run, "ROOT", tmp_path)
    assert not run.review_exists("a-1")
    (tmp_path / "queue" / "rvb-x-1.md").write_text("cwd: /x\nlane: any\nRanges\n## 1. rv-a-1 (a..b)\ntext\n\n## 2. rv-b-1 (a..c)\n")
    assert run.review_exists("a-1") and run.review_exists("b-1") and not run.review_exists("a")
    (tmp_path / "queue" / "rvb-x-1.md").rename(tmp_path / "taken" / "rvb-x-1.md")
    assert run.review_exists("a-1")

# merged from test_ready_note_rows_1094.py
from swarm.core.landing import ready


def test_a_note_row_does_not_replace_the_job_outcome(tmp_path):
    (tmp_path / "STATUS.tsv").write_text(
        "12:29Z\tcommandcode\tj-1\tok\tcommits=1\t2026-12-28T12:29Z\n"
        "12:29Z\t-\tj-1\ttask row skipped\tOperationalError: database is locked\t2026-12-28T12:29Z\n")
    assert ready._job_states(tmp_path)["j-1"] == "ok"
