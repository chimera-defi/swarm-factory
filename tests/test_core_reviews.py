"""When a branch counts as landed or reviewed: wrong answers lose work or merge a refused patch."""
import os, pathlib, time

import pytest

from conftest import git, lane, mkrepo, point_root


def _run(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    return run, st.root, mkrepo(tmp_path / "repo")


def _branch(repo, tid, text=None):
    git(repo, "checkout", "-q", "-b", f"lane/{tid}-swarm", "main")
    if text:
        (repo / f"{tid}.txt").write_text(text)
        git(repo, "add", f"{tid}.txt")
        git(repo, "commit", "-qm", tid)
    git(repo, "checkout", "-q", "main")


def test_a_branch_with_no_recorded_work_is_not_landed(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "empty")
    _branch(repo, "open", "x")
    (root / "out" / "empty.patch").write_text("diff")   # saved by a stopped job: it runs again
    (root / "STATUS.tsv").write_text("06:42Z\tplain\tempty\tstopped\trequeued\n")
    (root / "landed.txt").write_text("lane/empty-swarm\n")
    for tid in ("empty", "open"):
        assert not run.branch_landed(tid, str(repo)) and run.skip_reason(tid, str(repo), "do it\n") is None, tid


def test_a_drop_verdict_never_carries_to_a_rebased_twin(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "foo", "feature")
    (repo / "m.txt").write_text("m")
    git(repo, "add", "m.txt")
    git(repo, "commit", "-qm", "main moves")
    git(repo, "branch", "lane/foo-rebased-swarm", "lane/foo-swarm")
    git(repo, "checkout", "-q", "lane/foo-rebased-swarm")
    git(repo, "rebase", "-q", "main")
    git(repo, "checkout", "-q", "main")
    log = root / "out" / "rv-foo.plain.log"
    log.write_text("VERDICT: drop\n")
    assert not run.review_exists("foo-rebased", repo, "lane/foo-rebased-swarm")
    log.write_text("VERDICT: land\n")
    assert run.review_exists("foo-rebased", repo, "lane/foo-rebased-swarm"), "an unchanged patch is not reviewed twice"


def test_a_review_that_could_not_read_the_diff_is_no_verdict(swarm_stack, tmp_path):
    run, root, _ = _run(swarm_stack, tmp_path)
    (root / "out" / "rv-x.log").write_text("Review blocked: the target commit is not in this worktree.\nVERDICT: fix first\n")
    assert run.report_review({"id": "rv-x"}, "rv-x.log") is None


def test_a_read_only_review_verdict_is_marked_and_still_reads_as_land(swarm_stack, tmp_path):
    run, root, _ = _run(swarm_stack, tmp_path)
    (root / "out" / "rv-ro.log").write_text(
        "this sandbox has no git, no python3 and no checkout, so nothing was executed.\n"
        "Commands run: none.\nVERDICT: land — fine by the diff.\n")
    got = run.report_review({"id": "rv-ro"}, "rv-ro.log")
    assert got.startswith("land (read only)"), got
    from swarm.core.landing import ready
    assert ready.parse_verdict((root / "reports" / "rv-ro.md").read_text()) == "land"
    for line in ("land only if tests pass", "land after fixes", "fix — wrong land check", "drop"):   # the mark never changes a verdict
        text = f"Commands run: none.\nVERDICT: {line}\n"
        (root / "out" / "rv-ro.log").write_text(text)
        run.report_review({"id": "rv-ro"}, "rv-ro.log")
        assert ready.parse_verdict((root / "reports" / "rv-ro.md").read_text()) == ready.parse_verdict(text) != "land", line


def test_a_long_review_verdict_is_cut_at_a_word_and_names_its_report(swarm_stack, tmp_path):
    run, root, _ = _run(swarm_stack, tmp_path)
    body = "VERDICT: fix first — " + " ".join(f"word{i}" for i in range(60)) + "."
    (root / "out" / "rv-long.log").write_text(body)
    got = run.report_review({"id": "rv-long"}, "rv-long.log")
    assert len(got) <= 201 and got.endswith("…"), got
    assert got.split()[-2] in body.split(), "a cut verdict must not end mid-word"
    from swarm.core import notify
    old = notify.ROOT; notify.ROOT = root
    try:
        line = notify._line("rv-long", {"verdict": "reviewed", "detail": got})
    finally:
        notify.ROOT = old
    assert "verdict=reports/rv-long.md" in line, line


def test_a_continuation_starts_from_the_saved_branch_not_main(swarm_stack, tmp_path):
    run, _, repo = _run(swarm_stack, tmp_path)
    base = git(repo, "rev-parse", "HEAD").strip()
    _branch(repo, "a", "saved work")
    git(repo, "commit", "-q", "--allow-empty", "-m", "main moved on")
    task = {"id": "a-cont-cont", "cwd": str(repo), "brief": "b", "opts": {}}   # a-cont made no branch: walk back to a
    _, tree = run.worktree(task)
    assert (pathlib.Path(tree[1]) / "a.txt").read_text() == "saved work"
    assert tree[3] == base, "base must be where the carried work left main"


def test_a_regenerated_branch_ruling_brief_hits_the_same_nochange_target(swarm_stack, tmp_path):
    run, _, repo = _run(swarm_stack, tmp_path)
    head = git(repo, "rev-parse", "HEAD").strip()

    def body(intro, first="lane/one", sha="aaaaaaa", second="wt/two"):
        rows = [(first, sha, "x.py:1"), (second, "bbbbbbb", "y.py:2")]
        if intro.endswith("reordered"):
            rows.reverse()
        return (f"Rule on 2 old unmerged branches and port what main still lacks. {intro}\n"
                "Branches (tip; files whose lines are missing on main, with counts):\n"
                + "".join(f"- {name} {tip} {files}\n" for name, tip, files in rows))

    first = body("first wording")
    run.remember_nochange({"id": "rnl-x-1-1223", "cwd": str(repo), "brief": first, "start": head})
    assert run.skip_reason("rnl-x-1b-1223", str(repo), body("reordered")) == "no-change on this base before"
    assert run.skip_reason("rnl-x-1c-1223", str(repo), body("reordered", sha="ccccccc")) is None


def test_skip_reason_skips_resolvers_for_landed_or_dropped_targets(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "done1", "landed work")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge done1", "lane/done1-swarm")
    _branch(repo, "live1", "still open")
    (root / "dropped.tsv").write_text("lane/drop1-swarm\toperator: no\n")

    for tid in ("res-done1", "resb-done1", "rb-done1", "rb-repo-done1", "rbb-done1"):
        assert run.skip_reason(tid, str(repo), "resolve it\n") == "target already landed", tid
    for tid in ("res-drop1", "resb-drop1", "rb-drop1", "rb-repo-drop1", "rbb-drop1"):
        assert run.skip_reason(tid, str(repo), "resolve it\n") == "target dropped", tid
    for tid in ("res-live1", "rb-live1", "rb-repo-live1"):
        assert run.skip_reason(tid, str(repo), "resolve it\n") is None, tid


def test_resolver_is_judged_by_the_branch_its_brief_names_not_by_a_reused_sweep_name(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "sec-app", "yesterday's sweep")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge sec-app", "lane/sec-app-swarm")
    _branch(repo, "sec-app-t122608", "today's sweep")
    text = "Resolve the {} conflict of lane/{}-swarm{} (merge train, attempt 1/1).\n"

    for kind, tail in (("rebase", " onto main"), ("review-fix", "")):
        assert run.skip_reason("res-sec-app", str(repo), text.format(kind, "sec-app-t122608", tail)) is None, kind
        assert run.skip_reason("res-sec-app", str(repo), text.format(kind, "sec-app", tail)) == "target already landed", kind
    task = {"id": "res-sec-app", "cwd": str(repo), "brief": text.format("rebase", "sec-app-t122608", " onto main")}
    assert run.target_landed_or_dropped(task) == ""


def test_a_dated_sweep_gets_its_own_resolver(tmp_path):
    from swarm.core.landing import branch, resolve
    assert branch._resolver_id(branch._base_tid("sec-app-t122608-cont")) == "res-sec-app-t122608"
    (tmp_path / "done").mkdir(); (tmp_path / "STATUS.tsv").touch()
    (tmp_path / "done" / "res-sec-app-t122508.md").write_text("cwd: /x\n")
    assert not resolve._brief_done(tmp_path, "res-sec-app-t122608")
    assert not resolve._brief_done(tmp_path, "res-sec-app")


def test_resolver_ids_and_targets_collapse_dashes_the_same_way(tmp_path, monkeypatch):
    from swarm.core import gates, groom
    from swarm.core.landing import branch, resolve, restack, state
    old, rid, norm = "hunt-foo---help", "res-hunt-foo-help", "hunt-foo-help"
    assert branch._resolver_id(old) == rid and "--" not in rid
    assert state.resolver_tid(rid) == norm
    assert gates.requeue_target(rid) == gates.requeue_target("res-hunt-foo---help") == norm
    text = "Resolve the rebase conflict of lane/hunt-foo---help-swarm onto main.\n"
    branches, tids = resolve._resolver_targets(text, rid)
    assert tids == {norm} and branches == {"lane/hunt-foo---help-swarm"}
    (tmp_path / "dropped.tsv").write_text("lane/hunt-foo---help-swarm\toperator: no\n")
    assert resolve._resolver_target_state(tmp_path, "", branches, tids) == ("dropped", "lane/hunt-foo---help-swarm", "")
    q = tmp_path / "queue"; q.mkdir()
    (q / f"{rid}.md").write_text("cwd: /x\nlane: any\n" + text)
    assert any(b == rid for b, _t, _d in restack.live_briefs(tmp_path, "lane/hunt-foo---help-swarm", kinds=("res-",)))
    refs = {"lane/res-hunt-foo-help-swarm": "a" * 40}
    monkeypatch.setattr(groom.lp, "lane_tips", lambda cwd: refs)
    assert groom._successor_branch("/x/hunt", "lane/hunt-foo---help-swarm") == "lane/res-hunt-foo-help-swarm"
    assert restack._brief_for_branch(rid, "", "lane/hunt-foo---help-swarm", restack.tid("lane/hunt-foo---help-swarm"), restack.family("lane/hunt-foo---help-swarm"))


def test_skip_reason_skips_continuations_and_redos_of_landed_or_dropped_targets(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "done2", "landed work")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge done2", "lane/done2-swarm")
    _branch(repo, "live2", "still open")
    (root / "dropped.tsv").write_text("lane/drop2-swarm\toperator: no\n")
    (root / "STATUS.tsv").write_text("10:00Z\tplain\tdrop3\tdropped\toperator: no\n")

    for tid in ("done2-cont", "done2-cont-cont", "done2-again", "done2-again2"):
        assert run.skip_reason(tid, str(repo), "continue it\n") == "target already landed", tid
    for tid in ("drop2-cont", "drop2-again", "drop3-cont", "drop3-again"):
        assert run.skip_reason(tid, str(repo), "continue it\n") == "target dropped", tid
    for tid in ("live2-cont", "live2-again"):
        assert run.skip_reason(tid, str(repo), "continue it\n") is None, tid


def test_a_lost_redo_is_not_skipped_as_target_dropped(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "live4", "open work")
    (root / "dropped.tsv").write_text("lane/lost4-swarm\tstorm\tlost\n")
    body = "Redo after drop (LOST): the branch was lost in a storm; redo it.\n"
    assert run.skip_reason("lost4-rq", str(repo), body) is None


def test_the_review_and_retry_of_a_redo_run_until_the_redo_itself_is_dropped(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    git(repo, "checkout", "-q", "-b", "lane/lost5-again-swarm"); (repo / "redo.txt").write_text("x"); git(repo, "add", "redo.txt")
    git(repo, "commit", "-qm", "redone"); git(repo, "checkout", "-q", "main")
    (root / "dropped.tsv").write_text("lane/lost5-swarm\trejected:wrong: first try\n")
    (root / "STATUS.tsv").write_text("10:00Z\tplain\tlost5\tdropped\trejected:wrong: first try\n")
    (root / "done" / "lost5-again.md").write_text(f"cwd: {repo}\nlane: any\n\ntask\nRedo after drop (LOST): branch lane/lost5-swarm was dropped\n")
    review = "Review branch lane/lost5-again-swarm\n"
    assert run.skip_reason("rv-lost5-again", str(repo), review) is None, "the redo's own review does not carry the redo line"
    assert run.skip_reason("rb-repo-lost5-again", str(repo), "resolve it\n") is None
    assert run.skip_reason("lost5-cont", str(repo), "see 'Redo after drop (LOST):' in the notes\n") == "target dropped", "a quote is no redo"
    assert run.target_landed_or_dropped({"id": "lost5-again", "cwd": str(repo), "brief": "task"}, root) == ""
    with (root / "dropped.tsv").open("a") as f: f.write("lane/lost5-again-swarm\trejected:wrong: second try\n")
    assert run.skip_reason("rv-lost5-again", str(repo), review) == "target dropped"


def test_a_target_landed_between_scan_and_start_is_not_started(swarm_stack, tmp_path, monkeypatch):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "live3", "open work")
    body = "resolve it\n"
    assert run.skip_reason("res-live3", str(repo), body, fresh=False) is None
    git(repo, "merge", "-q", "--no-ff", "-m", "merge live3", "lane/live3-swarm")
    f = root / "queue" / "res-live3.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)
    monkeypatch.setattr(run, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(run._offload, "host_hold", lambda *a, **k: False)
    assert run.take("plain") is None, "a cached scan answer must not start a target that just landed"
    assert (root / "done" / "res-live3.md").exists()
    assert "target already landed" in (root / "STATUS.tsv").read_text()


def test_a_scan_answer_is_asked_again_once_main_moves(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "live4", "open work")
    wt = tmp_path / "wt4"
    git(repo, "worktree", "add", "-q", str(wt), "lane/live4-swarm")   # its HEAD stays put when main moves
    assert run.skip_reason("res-live4", str(wt), "resolve it\n", fresh=False) is None
    git(repo, "merge", "-q", "--no-ff", "-m", "merge live4", "lane/live4-swarm")
    assert run.skip_reason("res-live4", str(wt), "resolve it\n", fresh=False) == "target already landed"


def test_a_review_without_a_verdict_is_retried_once(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    from swarm.core import worker as _worker

    def finish_rv(tid, got="no-change", log_text="looks fine, forgot verdict\n", log_name=None):
        f = root / "taken" / f"{tid}.md"
        f.write_text(f"cwd: {repo}\nlane: any\nIndependent review.\n")
        if log_name != "-":
            log_name = f"{tid}.plain.log"
            (root / "out" / log_name).write_text(log_text)
        run.pools.active["plain"] = 1
        task = {"id": tid, "cwd": str(repo), "key": f"{repo}#rv", "brief": "Independent review.\n", "file": f, "opts": {}}
        run.running.append(task["key"])
        _worker._finish("plain", task, "ok", got, log_name, 0.0)

    finish_rv("rv-nov")
    retry_f = root / "queue" / "rv-nov-retry.md"
    assert retry_f.exists(), "verdict-less ok review must requeue once"
    assert "VERDICT: land | fix | drop." in retry_f.read_text()
    assert (root / "done" / "rv-nov.md").exists()
    retry_f.unlink()

    finish_rv("rv-nov-retry")
    assert not (root / "queue" / "rv-nov-retry.md").exists(), "already a retry: must not double-requeue"
    assert not (root / "queue" / "rv-nov-retry-retry.md").exists()

    finish_rv("rv-nov-rq")
    assert not (root / "queue" / "rv-nov-rq-retry.md").exists(), "already an -rq retry: must not requeue"

    finish_rv("rv-made", got="commits=1 sha=abc dirty=0")
    assert not (root / "queue" / "rv-made-retry.md").exists(), "a review that made commits must not requeue"

    finish_rv("rv-skip", log_name="-")
    assert not (root / "queue" / "rv-skip-retry.md").exists(), "skipped no-change review must not requeue"


def test_a_review_retry_waits_out_its_running_original(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "open", "x")
    tip = git(repo, "rev-parse", "lane/open-swarm").strip()
    body = f"cwd: {repo}\nlane: any\npri: 6\nrepo: {repo}\ncommit: {tip}\nIndependent review of commits abc..HEAD in this repo.\nBranch lane/open-swarm; main here is main.\n"
    (root / "taken" / "rv-open.md").write_text(body)
    (root / "STATUS.tsv").write_text("05:37Z\tplain\trv-open\tstart\t2026-12-25T05:37Z\n")

    retry_f = root / "queue" / "rv-open-retry.md"
    assert run.queue_brief(retry_f, body) is False and not retry_f.exists(), "retry not queued while the original review runs"
    assert run.skip_reason("rv-open-retry", str(repo), body) == "review still running: rv-open"

    (root / "STATUS.tsv").write_text("05:37Z\tplain\trv-open\tstart\n05:47Z\tplain\trv-open\tok\t582s\trv-open.plain.log\n")
    (root / "out" / "rv-open.plain.log").write_text("VERDICT: land\n")
    assert run.skip_reason("rv-open-retry", str(repo), body) == "review verdict already exists", "once the original ended with a verdict the retry is skipped"


def test_skip_reason_skips_a_review_of_a_branch_with_no_commits_ahead(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    git(repo, "checkout", "-q", "-b", "lane/quiet-swarm", "main")
    git(repo, "checkout", "-q", "main")
    assert run.skip_reason("rv-quiet", str(repo), "Review lane/quiet-swarm.\n") == "reviewed branch has no commits ahead"
    git(repo, "checkout", "-q", "lane/quiet-swarm")
    git(repo, "commit", "-q", "--allow-empty", "-m", "branch ahead")
    git(repo, "checkout", "-q", "main")
    assert run.skip_reason("rv-quiet", str(repo), "Review lane/quiet-swarm.\n") != "reviewed branch has no commits ahead"


def test_skip_reason_uses_the_owning_repo_base_when_the_default_branch_is_not_main(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    git(repo, "branch", "-m", "main", "astra62-build")
    git(repo, "checkout", "-q", "-b", "lane/custom-swarm")
    (repo / "custom.txt").write_text("work\n")
    git(repo, "add", "custom.txt")
    git(repo, "commit", "-qm", "custom")
    git(repo, "checkout", "-q", "astra62-build")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "lane/custom-swarm")
    assert run.skip_reason("rv-custom", str(wt), "Review lane/custom-swarm.\n") is None, "the owning repo's default branch is the base"


def test_the_review_only_lane_does_not_ask_git_about_builds_and_worked_bases_follow_the_ledger(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"plain": lane(), "subq": lane(tool="subq")})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    repo, asked = mkrepo(tmp_path / "repo"), []
    monkeypatch.setattr(run, "skip_reason", lambda tid, *a, **k: asked.append(tid))
    monkeypatch.setattr(run.reviews, "skip_reason", lambda tid, *a, **k: asked.append(tid))
    for tid in ("build-a", "rv-a"): run.claim.lane_refuses_brief("subq", tid, "any", str(repo), "do it\n", {}, tid.startswith("rv"), 1, 60, check_host=False)
    assert asked == ["rv-a"], "asking for every queued build holds the start lock for minutes"
    asked.clear()
    f = st.root / "queue" / "build-b.md"
    f.write_text(f"cwd: {repo}\nlane: any\ndo it\n"); os.utime(f, (time.time() - 60,) * 2)
    assert run.take("subq") is None and asked == [] and f.exists()
    ledger = st.root / "STATUS.tsv"
    ledger.write_text("10:00Z\tplain\ta\tok\tcommits=1\n")
    assert run.reviews.worked_bases() == {"a"}
    with ledger.open("a") as f: f.write("10:01Z\tplain\tb\tok\tcommits=2\n")
    assert run.reviews.worked_bases() == {"a", "b"}


def test_superseded_first_review(swarm_stack, tmp_path, monkeypatch):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "old", "changes")
    def skip(tid="rv-old", fresh=True):
        return run.skip_reason(tid, str(repo), "review", fresh=fresh)
    assert skip(fresh=False) is None
    ledger = root / "dropped.tsv"
    for successor in ("old-cont", "lane/old-retry-swarm@abcdef01", "rv-old"):
        ledger.write_text(f"lane/old-swarm\tsuperseded-by:{successor}\n")
        assert skip() is None
    ledger.write_text("lane/old-swarm\tsuperseded-by:new\tnew\n")
    assert skip(fresh=False) == skip() == "review target superseded"
    ledger.write_text("old\tsuperseded-by:new\tnew\n")   # a dropped.tsv row keyed by the job id (not the branch) counts too
    assert skip() == "review target superseded"
    ledger.write_text("lane/old-swarm\tsuperseded-by:new\tnew\n")
    assert skip("rv2-old") is None
    monkeypatch.setitem(run.pools.R, "tuning", {"skip_superseded_reviews": False})
    assert skip(fresh=False) is None
    monkeypatch.setitem(run.pools.R["tuning"], "skip_superseded_reviews", True)
    _branch(repo, "other", "changes")
    git(repo, "checkout", "-q", "lane/other-swarm")
    assert skip() is None


def test_review_owner_header_is_read_the_same_by_brief_reviewer_lander_and_unlanded(tmp_path):
    from swarm.core import brief, reviews
    from swarm.core.landing import branch
    from swarm.addons import unlanded
    root = tmp_path / "swarm"; (root / "done").mkdir(parents=True)
    (root / "done" / "x.md").write_text("cwd: /tmp\nreview: owner\nDo the work.\n")
    for tid in ("x", "x-retry2", "x-r2", "x-t2"):
        assert brief.brief_review(root, tid) == "owner", tid
        assert reviews.brief_review(tid, root) == "owner", tid
        assert branch._review_header(root, tid) == "owner" and branch._review_owner(root, tid), tid
        assert branch._review_owner(root, tid) and unlanded._review_owner(root, tid), tid


def test_a_done_review_brief_without_a_verdict_does_not_block_the_branch_s_review(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    _branch(repo, "verdone", "feature")
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "rv-verdone.md").write_text("cwd: %s\nlane: any\nIndependent review.\n" % repo)
    assert not run.review_exists("verdone", str(repo), "lane/verdone-swarm"), "verdict-less done review must not count"
    (root / "out").mkdir(exist_ok=True)
    (root / "out" / "rv-verdone.plain.log").write_text("VERDICT: land\n")
    assert run.review_exists("verdone", str(repo), "lane/verdone-swarm"), "a verdict is the branch's review"

def _repo_with_change(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text("changed\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def test_a_review_reads_its_commit_from_the_repo_behind_an_otherwise_empty_worktree(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "work"
    wt.mkdir()
    body = f"Independent review of commits {base[:10]}..HEAD in this repo."
    opts = {"repo": str(repo), "commit": head[:10]}
    cwd, text = run.rv_retarget("rv-x", str(wt), body, opts)
    assert cwd == str(repo), cwd
    assert opts["at"] == head
    assert f"commits {base[:10]}..{head}" in text
    assert "+changed" in run.subq_diff(cwd, text)


def test_a_review_whose_header_repo_points_at_a_worktree_finds_the_parent_repo(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/other-swarm", str(wt), "main")
    # the worktree is real and shares the repo; make the commit reachable only from the parent repo
    git(repo, "update-ref", "refs/swarm-box/box-1/lane/x", head)
    body = f"Independent review of commits {base[:10]}..HEAD in this repo."
    opts = {"repo": str(wt), "commit": head[:10]}
    cwd, text = run.rv_retarget("rv-y", str(wt / "gone"), body, opts)
    assert cwd == os.path.realpath(str(repo)), cwd
    assert opts["at"] == head and f"{base[:10]}..{head}" in text


def test_a_review_endpoint_living_in_the_repo_behind_the_worktree_is_not_rejected(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/other-swarm", str(wt), "main")
    brief = f"Independent review of commits {base[:10]}..{head} in this repo."
    branches = run.box_branches(brief, str(wt), strict=True)
    assert "main" in branches and head in branches and base[:10] in branches, branches


def test_a_review_queued_for_a_commit_in_the_parent_repo_is_taken(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    run = st.load("run")
    repo, base, head = _repo_with_change(tmp_path)
    wt = tmp_path / "work"
    wt.mkdir()
    f = st.root / "queue" / "rv-taken.md"
    f.write_text(f"cwd: {wt}\nlane: any\nrepo: {repo}\ncommit: {head[:10]}\n"
                 f"Independent review of commits {base[:10]}..HEAD in this repo.\n")
    os.utime(f, (time.time() - 300, time.time() - 300))
    task = run.take("free")
    assert task and task["id"] == "rv-taken", task
    assert task["cwd"] == str(repo) and task["opts"]["at"] == head, task



def test_a_review_whose_landhost_worktree_is_gone_reads_commit_from_job_brief_repo(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    run = st.load("run")
    repo, base, head = _repo_with_change(tmp_path)
    landhost = "landhost-example-org-202612300149"
    gone = st.root / "work" / landhost
    (st.root / "done").mkdir(exist_ok=True)
    (st.root / "done" / f"{landhost}.md").write_text(f"cwd: {repo}\nlane: commandcode\nrepo: {repo}\nLand it.\n")
    f = st.root / "queue" / "rv-landhosted.md"
    f.write_text(f"cwd: {gone}\nlane: any\nrepo: {gone}\ncommit: {head[:10]}\n"
                 f"Independent review of commits {base[:10]}..HEAD in this repo.\n")
    os.utime(f, (time.time() - 300, time.time() - 300))
    task = run.take("free")
    assert task and task["id"] == "rv-landhosted", task
    assert task["cwd"] == os.path.realpath(str(repo)), task["cwd"]
    assert task["opts"]["at"] == head

def test_a_review_whose_checkout_lacked_its_branch_records_no_verdict_and_needs_it_to_start(swarm_stack, tmp_path):
    run = swarm_stack({"free": lane()}).load("run")
    repo, base, head = _repo_with_change(tmp_path)
    git(repo, "branch", "lane/target-1-swarm", head)
    missing = ("The lane branch lane/target-1-swarm is missing from this worktree\n"
               "VERDICT: drop - branch lane/target-1-swarm is missing from this worktree\n")
    assert run.land_ready.review_outcome(missing)[0] is None, "an absent-branch drop is no verdict"
    assert run.land_ready.absent_drop(missing)
    assert run.land_ready.review_outcome("VERDICT: drop - branch is missing tests for the parser\n")[0] == "drop"
    assert run.review_target_present("rv-target-1", str(repo), "review lane/target-1-swarm", {})
    assert not run.review_target_present("rv-gone-1", str(repo), "review lane/gone-1-swarm", {})
    cwd, _ = run.rv_retarget("rv-target-1", str(repo), "review lane/target-1-swarm (git diff main...lane/target-1-swarm)", {})
    assert cwd == str(repo)
    with pytest.raises(AssertionError, match="review branch"):
        run.rv_retarget("rv-gone-1", str(repo), "review lane/gone-1-swarm (git diff main...lane/gone-1-swarm)", {})
    assert "lane/target-1-swarm" in run.box_branches(
        "review lane/target-1-swarm (git diff main...lane/target-1-swarm)", str(repo), strict=True)
    with pytest.raises(RuntimeError, match="review branch"):
        run.box_branches("review lane/gone-1-swarm (git diff main...lane/gone-1-swarm)", str(repo), strict=True)
