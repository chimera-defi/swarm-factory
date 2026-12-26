from swarm.core.telemetry import brief_type


def test_fix_brief_mentioning_review_is_build():
    assert brief_type("fix-1", "Fix the parser. The review found a regression in edge cases.") == "build"


def test_fix_brief_mentioning_read_only_is_build():
    assert brief_type("fix-2", "Fix X. The DB is opened read-only.") == "build"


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
