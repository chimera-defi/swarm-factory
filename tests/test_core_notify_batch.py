"""Routine job notices go out together; anything needing a decision goes at once."""
import threading
import time

import pytest

import swarm.core.notify_batch as batch
from test_core_notify_scheduler import _camp_push, notify


@pytest.mark.parametrize("verdict, rv, why, waits", [
    ("ok", "", "", True), ("ok", "land,land", "", True), ("no-change", "", "", True), ("noop", "", "", True),
    ("dropped", "", "lane=- void: repeat", True),
    ("ok", "drop", "", False), ("dropped", "", "lane=- operator: leave it", False),
    ("fail rc=1", "", "", False), ("stuck", "", "", False), ("stopped", "", "", False),
])
def test_only_routine_verdicts_wait(verdict, rv, why, waits):
    assert batch.quiet(verdict, rv, why) is waits


def _queued(root, tid, who="alice"):
    (root / "queue" / f"{tid}.md").write_text(f"cwd: /tmp\nlane: any\nby: {who}\nDo it.\n")


def test_results_wait_while_the_asker_has_jobs_in_flight_then_arrive_as_one_message(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    _queued(tmp_path, "later")
    finish("a1"); finish("a2")
    assert msgs == []
    (tmp_path / "queue" / "later.md").unlink()
    finish("a3")
    assert len(msgs) == 1 and all(f"{t} ok" in msgs[0] for t in ("a1", "a2", "a3")), msgs
    finish("a3", push=True)
    assert len(msgs) == 1, "each result is told once"


def test_a_failure_goes_at_once_and_takes_the_held_results_with_it(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    _queued(tmp_path, "later")
    finish("a1")
    finish("a2", "fail rc=1", "-")
    assert len(msgs) == 2 and "a2 fail" in msgs[0] and "a1 ok" in msgs[1], msgs


def test_a_held_result_is_sent_after_the_longest_wait(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    _queued(tmp_path, "later")
    finish("a1")
    assert msgs == []
    notify.completion_push(now=time.time() + batch.BATCH_S)
    assert len(msgs) == 1 and "a1 ok" in msgs[0], msgs


def test_a_failed_send_of_a_held_batch_is_retried(tmp_path, monkeypatch):
    finish, msgs = _camp_push(tmp_path, monkeypatch, {})
    down = [True]
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: False if down[0] else msgs.append(summary) or True)
    finish("a1")
    down[0] = False
    finish("a2")
    assert any("a1 ok" in m for m in msgs) and any("a2 ok" in m for m in msgs), msgs


def test_a_long_batch_is_split_to_fit_one_bus_summary(tmp_path):
    sent, marked = [], []
    held = {("alice", True, "", False): [(f"t{i}", f"t{i}", {}, {}, {}, 0.0) for i in range(12)]}
    batch.flush(tmp_path, held, batch.BATCH_S + 1, room=25, send=lambda text, *a: sent.append(text) or True, mark=lambda items, done: marked.extend(items),
                line=lambda base, info: base + "x" * 900, mailbox_of=lambda n: n, by_of=lambda t: None, posted=[], failed=[])
    assert len(sent[0]) <= batch.TEXT_MAX and len(marked) == 4


@pytest.mark.parametrize("why, held", [("FIX log=x", False), ("** Blocked", False), ("drop, floor exceeded", False), ("land** ok", True), ("land - correct", True)])
def test_a_lone_review_waits_only_when_it_says_land(why, held):
    groups = {}
    batch.add(groups, "rv-x", "rv-x", {"verdict": "reviewed"}, {"who": "alice"}, {}, 0.0, "", why)
    assert next(iter(groups))[1] is held


def test_ok_with_a_mailbox_posts_the_bus_row_and_does_not_wake_the_live_session(tmp_path, monkeypatch):
    from test_core_notify_scheduler import _push_case
    brief = "cwd: /w/repo\nlane: free\nby: alice\nDo the work.\n"
    wakes, posts = _push_case(tmp_path, monkeypatch, "alice", brief, mailboxes=("alice",), live=("alice",))
    assert posts == ["alice"] and wakes == [], (posts, wakes)


@pytest.mark.parametrize("verdict", ["fail rc=1", "stuck", "noop", "no-change"])
def test_fail_stuck_noop_and_nochange_still_wake_the_live_session(tmp_path, monkeypatch, verdict):
    from test_core_notify_scheduler import _push_case
    brief = "cwd: /w/repo\nlane: free\nby: alice\nDo the work.\n"
    wakes, posts = _push_case(tmp_path, monkeypatch, "alice", brief, verdict=verdict, mailboxes=("alice",), live=("alice",))
    assert posts == ["alice"] and wakes == ["alice"], (verdict, posts, wakes)


def test_ok_still_wakes_when_a_queued_brief_waits_on_it_after(tmp_path, monkeypatch):
    from test_core_notify_scheduler import _push_case
    brief = "cwd: /w/repo\nlane: free\nby: alice\nDo the work.\n"
    queued = ("next", "cwd: /w/repo\nlane: free\nby: bob\nafter: demo-job\nDo next.\n")
    wakes, posts = _push_case(tmp_path, monkeypatch, "alice", brief, mailboxes=("alice",), live=("alice",), queue_briefs=[queued])
    assert posts == ["alice"] and wakes == ["alice"], (posts, wakes)


def test_ok_still_wakes_for_an_on_done_session_wait(tmp_path, monkeypatch):
    from test_core_notify_scheduler import _push_case
    brief = "cwd: /w/repo\nlane: free\nby: alice\nDo the work.\n"
    notify.mark_on_done(tmp_path, "demo-job", "alice")
    wakes, posts = _push_case(tmp_path, monkeypatch, "alice", brief, mailboxes=("alice",), live=("alice",))
    assert posts == ["alice"] and wakes == ["alice"], (posts, wakes)


def test_register_on_done_marks_the_session_wait(tmp_path):
    (tmp_path / "queue").mkdir()
    p = tmp_path / "queue" / "j1.md"
    p.write_text("cwd: /tmp\nlane: free\nDo work\n")
    notify.register_on_done(tmp_path, ["j1"], "alice", lambda tid: "queue" if (tmp_path / "queue" / f"{tid}.md").exists() else None,
                            lambda who, text, owner, fallback=None: who)
    assert notify.on_done_waiting(tmp_path, "j1", "j1")
    assert p.read_text() == "cwd: /tmp\nlane: free\nDo work\n", "a worker may be taking the brief: it is never rewritten"
    with pytest.raises(SystemExit, match="already names asker alice"):
        notify.register_on_done(tmp_path, ["j1"], "bob", lambda tid: "queue", lambda who, text, owner, fallback=None: who)


def test_on_done_registrations_made_at_the_same_time_are_all_kept(tmp_path, monkeypatch):
    save, second = notify.notify_save, []

    def slow_save(p, d, indent=None):
        if not second:
            second.append(threading.Thread(target=notify.mark_on_done, args=(tmp_path, "b", "bob")))
            second[0].start(); second[0].join(0.2)
        save(p, d, indent=indent)

    monkeypatch.setattr(notify, "notify_save", slow_save)
    notify.mark_on_done(tmp_path, "a", "alice")
    second[0].join(5)
    assert [notify.on_done_who(tmp_path, t) for t in ("a", "b")] == ["alice", "bob"]


def test_a_job_with_no_asker_wakes_the_session_that_waits_for_it(tmp_path, monkeypatch):
    from test_core_notify_scheduler import _push_case
    notify.mark_on_done(tmp_path, "demo-job", "alice")
    wakes, _ = _push_case(tmp_path, monkeypatch, "rv", "cwd: /w/repo\nlane: free\nDo the work.\n", mailboxes=("alice",), live=("alice",))
    assert wakes == ["alice"] and not notify.on_done_waiting(tmp_path, "demo-job")
