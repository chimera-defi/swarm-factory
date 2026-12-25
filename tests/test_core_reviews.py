"""When a branch counts as landed or reviewed: wrong answers lose work or merge a refused patch."""
import pathlib

from conftest import git, lane, mkrepo, point_root


def _run(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()})
    import run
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


def test_a_continuation_starts_from_the_saved_branch_not_main(swarm_stack, tmp_path):
    run, _, repo = _run(swarm_stack, tmp_path)
    base = git(repo, "rev-parse", "HEAD").strip()
    _branch(repo, "a", "saved work")
    git(repo, "commit", "-q", "--allow-empty", "-m", "main moved on")
    task = {"id": "a-cont-cont", "cwd": str(repo), "brief": "b", "opts": {}}   # a-cont made no branch: walk back to a
    _, tree = run.worktree(task)
    assert (pathlib.Path(tree[1]) / "a.txt").read_text() == "saved work"
    assert tree[3] == base, "base must be where the carried work left main"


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


def test_a_review_without_a_verdict_is_retried_once(swarm_stack, tmp_path):
    run, root, repo = _run(swarm_stack, tmp_path)
    from swarm.core import worker as _worker

    def finish_rv(tid, got="no-change", log_text="looks fine, forgot verdict\n", log_name=None):
        f = root / "taken" / f"{tid}.md"
        f.write_text(f"cwd: {repo}\nlane: any\nIndependent review.\n")
        if log_name != "-":
            log_name = f"{tid}.plain.log"
            (root / "out" / log_name).write_text(log_text)
        run.active["plain"] = 1
        task = {"id": tid, "cwd": str(repo), "key": f"{repo}#rv", "brief": "Independent review.\n", "file": f, "opts": {}}
        run.running.append(task["key"])
        _worker._finish("plain", task, "ok", got, log_name, 0.0)

    finish_rv("rv-nov")
    retry_f = root / "queue" / "rv-nov-retry.md"
    assert retry_f.exists(), "verdict-less ok review must requeue once"
    assert "VERDICT: land or VERDICT: drop." in retry_f.read_text()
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
