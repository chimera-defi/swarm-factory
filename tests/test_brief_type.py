import pytest

from swarm.core.telemetry import brief_type


@pytest.mark.parametrize("job,text", [
    ("fix-1", "Fix the parser. The review found a regression in edge cases."),
    ("fix-2", "Fix X. The DB is opened read-only."),
], ids=["mentions-review", "mentions-read-only"])
def test_fix_brief_mentioning_review_or_read_only_is_build(job, text):
    assert brief_type(job, text) == "build"


def test_rv_id_is_review():
    assert brief_type("rv-abc", "Do the thing.") == "review"


def test_review_first_line_is_review():
    assert brief_type("t1", "Review the diff of branch Y. VERDICT: land or fix") == "review"


def test_list_every_is_scan():
    assert brief_type("s1", "List every call site of Z. Change nothing.") == "scan"


def test_design_propose_is_plan():
    assert brief_type("p1", "Design the schema, propose options.") == "plan"


def test_paths_header_code_is_build():
    assert brief_type("b1", "paths: src/swarm/core/worker.py\nClean up the review notes.\n") == "build"


def test_hamster_sec_hunt_ids_are_review():
    for j in ("hamster-rv-1", "sec-9", "hunt-3"):
        assert brief_type(j, "Read-only survey of logs.") == "review"


def test_review_brief_with_later_fix_ask_is_review():
    assert brief_type("t2", "Review the diff of branch Y. Fix every regression you find.") == "review"


def test_body_mention_of_review_is_review():
    assert brief_type("t3", "Please review the current diff and report your findings.") == "review"

def test_resolver_review_fix_brief_is_build_not_review():
    text = ("cwd: /r\nlane: any\npri: 7\nparallel: yes\nreview: none\n"
            "Resolve the review-fix conflict of lane/x-swarm (merge train, attempt 1/1).\n"
            "Review branch: lane/rv-x-swarm\nBranch intent (brief x): Fix the parser.\n")
    assert brief_type("res-x", text) == "build"
    assert brief_type("resb-y", "Resolve the rebase conflict of lane/y-swarm onto main. Review branch: lane/rv-y-swarm\n") == "build"


def test_change_verb_after_a_sentence_start_is_build():
    assert brief_type("t6", "Summarise the logs. Fix the off-by-one in the parser.") == "build"


def test_numbered_or_polite_first_review_is_review():
    assert brief_type("t4", "1. Please review the current diff.") == "review"
    assert brief_type("t5", "Kindly re-review the current diff.") == "review"


def test_refill_brief_is_scan_whatever_the_quoted_ask_says():
    from types import SimpleNamespace
    from swarm.core import refill
    env = SimpleNamespace(LEDGER="/l")
    words = 'Review the plan, merge the PR, and fix anything missing. Review again.'
    text = refill.brief(env, "1079", words, "owner-a", "12280558")
    assert text.startswith("cwd: /l\nlane: any\n")
    assert brief_type("refill-1079-12280558", text) == "scan"


def test_rv_and_plan_briefs_keep_codex_kinds():
    assert brief_type("rv-abc", "Review the diff.\n") == "review"
    assert brief_type("plan-x", "Design the schema, propose options.\n") == "plan"


@pytest.mark.parametrize("text", [
    "Second design pass on the map view. Edit map.js and commit.",
    "Second design pass ... Edit map.js and commit.",
], ids=["sentence", "ellipsis"])
def test_design_pass_edit_file_commit_is_build_not_ok_noop(text):
    from swarm.core.telemetry_ingest import success_of
    assert brief_type("bf-map", text) == "build"
    assert success_of("work", "build", True, "no-change", text, "", report=False, expected=False) is False


def test_deeply_nested_continue_briefs_do_not_recurse_to_death():
    block = "Continue bf-deep: your worktree already holds the commits.\nOriginal brief:\n"
    assert brief_type("bf-deep-cont", block * 1200 + "Fix the parser.\n") == "build"
    assert brief_type("bf-deep-cont", block * 40 + "Review the diff of branch Y. VERDICT: land or fix\n") == "review"
    inner = "Continue bf-x: keep going.\nOriginal brief:\nReview the diff of branch Y. VERDICT: land or fix\n"
    assert brief_type("bf-x-cont", inner) == "review"
