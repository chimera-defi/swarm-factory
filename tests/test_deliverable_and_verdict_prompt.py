"""Jobs are told what to leave behind, and review prompts require a final VERDICT: land|fix|drop line."""
from swarm.core import brief as B, claim, gates, history as H, worker
from swarm import cli


def test_job_prompt_says_leave_behind(monkeypatch):
    monkeypatch.setattr(worker, "_run", gates)
    tree = ("/r", "/r/work/x", "lane/t-swarm", "HEAD")
    out = worker.job_local(3600, tree=tree, brief="b")
    assert gates.LEAVE_BEHIND in out
    assert "commit on your branch or the named report file" in out
    assert gates.LEAVE_BEHIND in gates.report_commit_line(tree, "write docs/REPORT.md")
    assert "what to leave behind" in cli.TEMPLATE


def test_add_lint_warns_when_brief_names_no_deliverable():
    bare = "cwd: /x\nlane: any\nFix the parser and run the narrow test.\n"
    named = "cwd: /x\nlane: any\nWrite the report to reports/r.md.\n"
    assert "leave behind" in B.deliverable_warning(bare)
    assert B.deliverable_warning(named) == ""


def test_review_prompts_require_final_land_fix_drop_line():
    assert "End with a final line: VERDICT: land | fix | drop" in H.RV_ASK
    assert "run its new tests on the base code" in H.RV_ASK
    assert "End with exactly: VERDICT: land | fix | drop" in claim.REVIEW


def test_a_reviewer_that_commits_code_runs_the_whole_suite_before_land():
    line = "If you commit code, run the whole suite before land."
    assert line in H.RV_ASK and "cannot run tests" in claim.REVIEW   # subq and hamster only see the diff
