"""Jobs are told what to leave behind, and review prompts require a final VERDICT: land|fix|drop line."""
import json

from conftest import REPO, git, lane, mkrepo, point_root
from swarm.core import brief as B, claim, gates, history as H, notify, telemetry, worker
from swarm.core.landing import state as landing_state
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
    assert "Name any address, host, user or key file name" in H.RV_ASK
    assert "End with exactly: VERDICT: land | fix | drop" in claim.REVIEW


def test_a_review_brief_says_to_run_the_behaviour_or_write_untested(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    from swarm.core import reviews
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(reviews, "sensitive_diff", lambda *a, **k: False)
    monkeypatch.setattr(reviews, "tiny_review", lambda *a, **k: False)
    monkeypatch.setattr(reviews, "review_exists", lambda *a, **k: False)
    assert reviews.queue_review("job", str(repo), "HEAD", base)
    text = (st.root / "queue" / "rv-job.md").read_text()
    sentence = 'Run the changed behaviour on the broken case and name the command and its result; if nothing could be run, write "untested".'
    assert sentence in text and sentence in H.RV_ASK
    assert text.splitlines()[0] == f"cwd: {repo}"


def test_a_reviewer_that_commits_code_runs_the_whole_suite_before_land():
    line = "If you commit code, run the whole suite before land."
    assert line in H.RV_ASK and "cannot run tests" in claim.REVIEW   # subq and hamster only see the diff


def test_scan_plan_and_report_only_briefs_are_not_told_to_commit_a_change():
    for kind, text in (("scan", "List every caller of foo() with file:line."),
                       ("plan", "Propose the design for the parser."),
                       ("build", "cwd: /x\nlane: any\nReport-only: list every caller of foo() with file:line.\n")):
        out = B.with_deliverable_line(text, kind)
        assert out != text and B.REPORT_DELIVERABLE_LINE in out and "commit your change" not in out, (kind, out)


def test_job_tail_asks_for_commit_test_command_and_not_run(swarm_stack):
    st = swarm_stack({"free": lane()})
    tail = st.load("run").job_tail(3600).lower()
    assert "commit sha" in tail and "exact test command" in tail and "what you did not run" in tail


def test_job_fixed_names_the_test_files_on_the_command_line(swarm_stack):
    st = swarm_stack({"free": lane()})
    t = st.load("run").job_fixed(False)
    assert "Run the narrowest test that proves your change, not the whole suite." in t
    assert "Name the test files on the command line (a bare pytest collects everything)." in t
    assert st.load("run").job_fixed(True)[: len(t)] == t   # the clause stays job-independent, so the shared cache prefix holds


def test_reviewer_guidance_recomputes_key_numbers():
    rv = json.loads((REPO / "src/swarm/core/frames.json").read_text())["rv"]
    frame = (rv.get("head", "") + " " + rv.get("tail", "")).lower()
    assert "recompute key numbers" in frame and "own code" in frame
    skill = (REPO / "skills/swarm/SKILL.md").read_text().lower()
    assert "recompute key numbers" in skill and "own code" in skill
    using = REPO / "USING.md"   # this installation's own guide: not in the public copy
    assert not using.exists() or "recompute them with your own code" in using.read_text().lower()


def test_two_jobs_in_one_repo_share_longest_fixed_prefix(swarm_stack, tmp_path):
    model = "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"
    st = swarm_stack({"fireworks": lane(model=model)}, frames={"ab": 1})
    run = st.load("run")
    repo = str(tmp_path / "repo")
    ta = (repo, str(tmp_path / "wt-a"), "lane/job-a-1225-swarm", "base")
    tb = (repo, str(tmp_path / "wt-b"), "lane/job-b-1225-swarm", "base")
    ba = f"cwd: {repo}\nlane: fireworks\nTask a.\n"
    bb = f"cwd: {repo}\nlane: fireworks\nTask b.\n"
    L = lane(model=model)
    fa, _ = run.frames.wrap("job-a", ba, "build", "fireworks", L)
    fb, _ = run.frames.wrap("job-b", bb, "build", "fireworks", L)
    pa = run.job_prompt(fa, repo, ta, 3600, False, ba)
    pb = run.job_prompt(fb, repo, tb, 1800, False, bb)
    fixed = run.search_hygiene() + run.job_fixed(False)
    head = fa[:fa.index(ba)]
    shared = len(fixed) + len(head)
    assert pa[:shared] == pb[:shared] == fixed + head
    assert pa[shared:].splitlines()[2] != pb[shared:].splitlines()[2]
    assert len(fixed) > 300 and ta[1] not in pa[:shared] and tb[1] not in pb[:shared]
    assert "3600" not in pa[:shared] and "1800" not in pb[:shared]


def _put(root, d, tid, text):
    (root / d).mkdir(parents=True, exist_ok=True)
    (root / d / f"{tid}.md").write_text(text)


def test_notify_brief_text_prefers_queue_merged_then_done(tmp_path):
    _put(tmp_path, "done", "bf-1", "done copy")
    assert notify.brief_text(tmp_path, "bf-1") == "done copy"
    _put(tmp_path, "queue-merged", "bf-1", "merged copy")
    assert notify.brief_text(tmp_path, "bf-1") == "merged copy"
    assert notify.brief_text(tmp_path, "missing") == ""


def test_telemetry_brief_text_at_prefers_done_then_taken(tmp_path):
    _put(tmp_path, "taken", "bf-2", "taken copy")
    assert telemetry.brief_text_at(tmp_path, "bf-2") == "taken copy"
    _put(tmp_path, "done", "bf-2", "done copy")
    assert telemetry.brief_text_at(tmp_path, "bf-2") == "done copy"
    assert telemetry.brief_text_at(tmp_path, "missing") == ""


def test_landing_state_brief_text_matches_the_copies(tmp_path):
    _put(tmp_path, "queue", "bf-3", "queued")
    assert landing_state.brief_text(tmp_path, "bf-3", dirs=("done", "taken", "queue")) == "queued"
    assert notify.brief_text(tmp_path, "bf-3") == landing_state.brief_text(tmp_path, "bf-3", dirs=("queue-merged", "done", "taken", "queue", "queue-parked"))


def test_routing_lines_below_an_unknown_line_go_back_into_the_header():
    text = "cwd: /x\nlane: any\nkind: scan\nwhere: host\nrun: make\npri: 7\n\nDo it.\nrepo: stays text\n"
    fixed, moved = B.lift_headers(text)
    assert moved == ["where", "pri"] and B.parse_headers(fixed)[0] == {"cwd": "/x", "lane": "any", "where": "host", "pri": "7"}
    assert "kind: scan\nrun: make\n\nDo it.\nrepo: stays text\n" in fixed, "a command in task text never becomes the job's command"
    for same in ("cwd: /x\nlane: any\nwhere: host\n\nDo it.\n", "cwd: /x\nlane: any\nFix this.\nwhere: host\n", "no header\nwhere: host\n"):
        assert B.lift_headers(same) == (same, [])
