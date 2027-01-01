"""A lane whose `only` lists brief types takes those types and its own pins; a refill check is a scan, so it stays off such a lane."""
import os
import time
from types import SimpleNamespace

from conftest import lane
from swarm.core import queue, refill, scheduler


def _stack(swarm_stack, only="review,plan"):
    L = {"work": lane(tool="opencode", model="m", gateway="g", cap=2),
         "codex": lane(tool="codex", model="gpt-6.3-astra", gateway="codex", cap=1, only=only)}
    r = swarm_stack(L).load("run")
    r.pools.active.update(work=0, codex=0)
    return r


def _why(r, name, tid, text, tmp_path, want="any"):
    headers, body = r._parse_brief(text)
    opts = {k: v for k, v in headers.items() if k not in ("cwd", "lane", "where")}
    return r.lane_refuses_brief(name, tid, want, str(tmp_path), body, opts, tid.startswith("rv"), 1, 60, check_host=False)


def _refill(words):
    return refill.brief(SimpleNamespace(LEDGER="/l"), "1079", words, "a", "12280558")


def test_refill_scan_stays_off_a_review_and_plan_lane(swarm_stack, tmp_path):
    r = _stack(swarm_stack)
    for words in ("review the plan and merge the PR. Fix it.", "Review again", "plan the design"):
        assert _why(r, "codex", "refill-1079-12280558", _refill(words), tmp_path) == "kind"
        assert _why(r, "work", "refill-1079-12280558", _refill(words), tmp_path) == "", "a lane with no list still takes it"


def test_builds_stay_off_it_but_reviews_plans_and_pins_do_not(swarm_stack, tmp_path):
    r = _stack(swarm_stack)
    build = "cwd: /l\nlane: any\nFix the bug in a.py.\n"
    assert _why(r, "codex", "fix-a", build, tmp_path) == "kind"
    assert _why(r, "codex", "fix-a", build, tmp_path, want="codex") == "", "a job pinned to the lane runs there"
    assert _why(r, "codex", "rv-x", "cwd: /l\nlane: any\nReview the diff of branch Y. VERDICT: land or fix\n", tmp_path) == ""
    assert _why(r, "codex", "plan-x", "cwd: /l\nlane: any\nDesign the schema, propose options.\n", tmp_path) == ""


def test_the_older_values_and_no_list_are_unchanged(swarm_stack, tmp_path):
    build, rv = "cwd: /l\nlane: any\nFix the bug in a.py.\n", "cwd: /l\nlane: any\nReview the diff.\n"
    r = _stack(swarm_stack, "rv")
    assert (_why(r, "codex", "fix-a", build, tmp_path), _why(r, "codex", "rv-a", rv, tmp_path)) == ("review-only lane", "")
    r = _stack(swarm_stack, "build")
    assert (_why(r, "codex", "fix-a", build, tmp_path), _why(r, "codex", "rv-a", rv, tmp_path)) == ("", "lane takes no reviews")
    r = _stack(swarm_stack, "")
    assert _why(r, "codex", "refill-1079-12280558", _refill("x"), tmp_path) == ""


def test_take_leaves_a_refill_check_for_another_lane(swarm_stack):
    r = _stack(swarm_stack)
    cwd = r.ROOT
    (r.QUEUE / "refill-1-1.md").write_text(_refill("review the plan").replace("cwd: /l", f"cwd: {cwd}", 1).replace("where: host\n", "", 1))
    old = time.time() - 60; os.utime(r.QUEUE / "refill-1-1.md", (old, old))   # take skips files younger than 5 s
    assert r.take("codex") is None
    got = r.take("work")
    assert got and got["id"] == "refill-1-1", (r.refuse_why, r.skip_counts)


def test_the_idle_sweep_and_the_requeue_check_read_the_list_like_claim_does():
    L = lane(tool="codex", model="m", gateway="codex", cap=1, only="review,plan", any=1, privacy="any")
    def fits(kind, want="any"):
        brief = {"id": "x", "cwd": "/l", "want": want, "rv": kind == "review", "type": kind, "priv": False}
        return scheduler.sweep_lane_match("codex", L, brief, {"lanes": {"codex": L}}, lambda cwd: True, env=None)
    assert [fits(k) for k in ("review", "plan", "build", "scan")] == [True, True, False, False]
    assert fits("build", want="codex"), "a pinned job still matches"
    left = lambda only: queue._lane_left({"lanes": {"codex": {"only": only}}}, set())
    assert [left(o) for o in ("", "build", "build,scan", "rv", "review,plan")] == [True, True, True, False, False]
