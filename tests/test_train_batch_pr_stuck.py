"""A batch PR that already merged, closed or cannot merge is cleared instead of blocking its repo's READY rows forever."""
import pathlib, types

import pytest

from swarm.core.landing import train as M


def _pass(tmp_path, gh, b):
    p = object.__new__(M.Pass)
    p.root = tmp_path
    p.st = {"branches": {br: {"state": "tested"} for br in b["branches"]}, "pr_batches": {str(tmp_path / "repo"): b}}
    p.results = []
    p._gh = gh
    p.cleared = []
    p.merged = []
    p._pr_clear = lambda repo, batch: (p.cleared.append(batch), p.st["pr_batches"].pop(str(repo), None))
    p._pr_merged = lambda repo, name, dflt, upstream, batch, sel: p.merged.append(batch)
    return p


def _batch(step="checks"):
    return {"head": "trainpr-repo-1", "pr": "12", "sha": "a" * 40, "step": step, "fam": "trainpr-repo-abc",
            "branches": ["lane/aa-swarm"], "wt": "/nonexistent/work/trainpr-repo-1"}


def test_merged_batch_pr_marks_branches_merged_and_clears_batch(tmp_path):
    b = _batch()
    calls = []
    def gh(repo, *args):
        calls.append(args)
        if args[:2] == ("pr", "checks"): return 1, "no checks reported on the 'trainpr-repo-1' branch"
        if args[:2] == ("pr", "view"): return 0, '{"state":"MERGED","mergeable":"UNKNOWN"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.merged == [b] and not p.cleared


def test_closed_batch_pr_is_cleared_not_awaited(tmp_path):
    b = _batch()
    def gh(repo, *args):
        if args[:2] == ("pr", "checks"): return 1, "no checks reported on the 'trainpr-repo-1' branch"
        if args[:2] == ("pr", "view"): return 0, '{"state":"CLOSED","mergeable":"UNKNOWN"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged and not p.st["pr_batches"]
    assert any("closed unmerged" in r for r in p.results)


def test_no_checks_reported_on_open_pr_proceeds_to_merge(tmp_path):
    b = _batch()
    def gh(repo, *args):
        if args[:2] == ("pr", "checks"): return 1, "no checks reported on the 'trainpr-repo-1' branch"
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"MERGEABLE"}'
        if args[:2] == ("pr", "merge"): return 0, "merged"
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.merged == [b] and not p.cleared


def test_conflicting_batch_pr_is_cleared_for_a_fresh_batch(tmp_path):
    b = _batch()
    def gh(repo, *args):
        if args[:2] == ("pr", "checks"): return 0, "test\tpass"
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"CONFLICTING"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged


def test_merge_failure_on_conflicting_pr_clears_batch(tmp_path):
    b = _batch(step="merge")
    def gh(repo, *args):
        if args[:2] == ("pr", "merge"): return 1, "GraphQL: Pull Request has merge conflicts"
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"CONFLICTING"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged


def test_pending_checks_still_wait(tmp_path):
    b = _batch()
    def gh(repo, *args):
        if args[:2] == ("pr", "checks"): return 1, "test\tpending"
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"MERGEABLE"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert not p.cleared and not p.merged and b["step"] == "checks"
    assert any("checks not green yet" in r for r in p.results)


def test_review_that_ended_without_a_verdict_clears_batch(tmp_path, monkeypatch):
    b = _batch(step="review")
    (tmp_path / "done").mkdir()
    (tmp_path / "done" / "rv-trainpr-repo-abc.md").write_text("note only, no checkout\n")
    monkeypatch.setattr(M._rd, "verdict", lambda *a, **k: "none")
    p = _pass(tmp_path, lambda *a: (1, ""), b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged
    assert any("review ended without a verdict" in r for r in p.results)


def test_review_still_running_is_awaited(tmp_path, monkeypatch):
    b = _batch(step="review")
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "rv-trainpr-repo-abc.md").write_text("review\n")
    monkeypatch.setattr(M._rd, "verdict", lambda *a, **k: "none")
    p = _pass(tmp_path, lambda *a: (1, ""), b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert not p.cleared and any("awaiting its review" in r for r in p.results)


def test_batch_review_brief_runs_in_the_batch_worktree(tmp_path, monkeypatch):
    root, repo, wt = tmp_path, tmp_path / "repo", tmp_path / "work" / "trainpr-repo-1"
    headsha, mb = "b" * 40, "c" * 40
    enqueued = []
    monkeypatch.setattr(M, "_worktree", lambda r, w, u: "")
    monkeypatch.setattr(M, "_g", lambda *a, **k: (1, "") if "diff" in a and "--quiet" in a else (0, ""))
    monkeypatch.setattr(M, "_enqueue", lambda r, rid, text: enqueued.append((rid, text)) or True)
    monkeypatch.setattr(M, "_base_tid", lambda tid, r: tid)
    def fake_git(r, *a, **k):
        if "rev-parse" in a and "HEAD" in a: return headsha
        if "merge-base" in a: return mb
        if "diff" in a: return "1"
        return ""
    monkeypatch.setattr(M, "git", fake_git)
    p = object.__new__(M.Pass)
    p.root, p.st, p.results = root, {"branches": {}, "pr_batches": {}}, []
    p._gh = lambda *a, **k: (0, "https://github.com/x/y/pull/12")
    b = p._pr_open(repo, "repo", "main", "origin/main", [("lane/aa-swarm", "aa", "repo", True)], p.st["pr_batches"])
    assert b is not None
    rid, text = enqueued[0]
    assert rid.startswith("rv-")
    assert text.startswith(f"cwd: {wt}\n"), text.splitlines()[0]
    assert f"repo: {repo}\n" in text and f"commit: {headsha}\n" in text


def test_batch_pr_merge_names_landed_branches_in_the_merge_subject(tmp_path):
    b = _batch(step="checks")
    b["branches"] = ["lane/aa-swarm", "lane/bb-swarm"]
    calls = []
    def gh(repo, *args):
        calls.append(args)
        if args[:2] == ("pr", "checks"): return 1, "no checks reported on the 'trainpr-repo-1' branch"
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"MERGEABLE"}'
        if args[:2] == ("pr", "merge"): return 0, "merged"
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    merge = [a for a in calls if a[:2] == ("pr", "merge")][0]
    subject = merge[merge.index("--subject") + 1]
    assert "lane/aa-swarm" in subject and "lane/bb-swarm" in subject


def test_batch_pr_body_lists_every_landed_branch(tmp_path, monkeypatch):
    root, repo, wt = tmp_path, tmp_path / "repo", tmp_path / "work" / "trainpr-repo-1"
    headsha, mb = "b" * 40, "c" * 40
    calls = []
    monkeypatch.setattr(M, "_worktree", lambda r, w, u: "")
    monkeypatch.setattr(M, "_g", lambda *a, **k: (1, "") if "diff" in a and "--quiet" in a else (0, ""))
    monkeypatch.setattr(M, "_enqueue", lambda r, rid, text: True)
    monkeypatch.setattr(M, "_base_tid", lambda tid, r: tid.split("-")[0])
    def fake_git(r, *a, **k):
        if "rev-parse" in a and "HEAD" in a: return headsha
        if "merge-base" in a: return mb
        if "diff" in a: return "1"
        return ""
    monkeypatch.setattr(M, "git", fake_git)
    p = object.__new__(M.Pass)
    p.root, p.st, p.results = root, {"branches": {}, "pr_batches": {}}, []
    def gh(r, *a, **k):
        calls.append(a)
        return 0, "https://github.com/x/y/pull/12"
    p._gh = gh
    elig = [("lane/aa-swarm", "aa", "repo", True), ("lane/bb-swarm", "bb", "repo", True)]
    assert p._pr_open(repo, "repo", "main", "origin/main", elig, p.st["pr_batches"]) is not None
    create = [a for a in calls if a[:2] == ("pr", "create")][0]
    body = create[create.index("--body") + 1]
    assert "lane/aa-swarm" in body and "lane/bb-swarm" in body


def test_merged_pr_at_review_step_is_recorded(tmp_path):
    b = _batch(step="review")
    def gh(repo, *args):
        if args[:2] == ("pr", "view"): return 0, '{"state":"MERGED","mergeable":"UNKNOWN"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.merged == [b] and not p.cleared


def test_closed_pr_at_review_step_is_cleared(tmp_path):
    b = _batch(step="review")
    def gh(repo, *args):
        if args[:2] == ("pr", "view"): return 0, '{"state":"CLOSED","mergeable":"UNKNOWN"}'
        raise AssertionError(args)
    p = _pass(tmp_path, gh, b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged
    assert any("closed unmerged" in r for r in p.results)


def test_finished_review_with_no_log_clears_batch_via_reviewed_status(tmp_path):
    from swarm.core.landing import resolve
    b = _batch(step="review")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-trainpr-repo-abc.lane.reviewed").write_text("a" * 40)
    (tmp_path / "STATUS.tsv").write_text("2026-12-31T12:00:00Z\tlane\trv-trainpr-repo-abc\treviewed\tdone\n")
    assert resolve._brief_done(tmp_path, "rv-" + b["fam"])
    p = _pass(tmp_path, lambda *a: (1, ""), b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged
    assert any("review ended without a verdict" in r for r in p.results)


def test_finished_review_with_long_batch_family_clears_batch(tmp_path, monkeypatch):
    from swarm.core.paths import fit_id
    b = _batch(step="review")
    b["fam"] = "trainpr-" + "a" * 70 + "-12345678"
    rid = fit_id("rv-", b["fam"])
    assert rid != "rv-" + b["fam"]
    (tmp_path / "done").mkdir()
    (tmp_path / "done" / f"{rid}.md").write_text("note only, no verdict\n")
    monkeypatch.setattr(M._rd, "verdict", lambda *a, **k: "none")
    p = _pass(tmp_path, lambda *a: (1, ""), b)
    p._pr_step(tmp_path / "repo", "repo", "main", "origin/main", b)
    assert p.cleared == [b] and not p.merged
    assert any("review ended without a verdict" in r for r in p.results)


def test_held_repo_existing_batch_is_reconciled_without_new_pr_or_merge(tmp_path):
    import os, time
    from swarm.core.landing import train as M
    repo = tmp_path / "widget"
    repo.mkdir()
    b = _batch()
    p = object.__new__(M.Pass)
    p.root = tmp_path
    p.now = time.time()
    p.cfg = {"hold": [{"repo": str(repo), "owner": "widget-owner", "why": "owner review", "until": time.time() + 3600}]}
    p.st = {"branches": {"lane/aa-swarm": {"state": "tested"}}, "pr_batches": {os.path.realpath(str(repo)): b}}
    p.results, p.by_repo = [], {}
    p.pr_only = {os.path.realpath(str(repo))}
    p._pr_barred = lambda r: False
    p.cleared, p.merged = [], []
    p._pr_clear = lambda r, batch: (p.cleared.append(batch), p.st["pr_batches"].pop(os.path.realpath(str(r)), None))
    p._pr_merged = lambda r, name, dflt, upstream, batch, sel: p.merged.append(batch)
    def gh(r, *args):
        if args[:2] == ("pr", "view"): return 0, '{"state":"MERGED","mergeable":"UNKNOWN"}'
        raise AssertionError(args)
    p._gh = gh
    p.pr_flow()
    assert p.merged == [b] and not p.cleared


def test_pr_flow_reconciles_before_the_test_phases(tmp_path):
    from swarm.core.landing import train as M
    p = object.__new__(M.Pass)
    calls = []
    p.cfg, p.by_repo, p.runs, p.per_tick = {}, {}, {}, 1
    p.order = lambda: []
    p.mark = lambda phase: None
    p._fan = lambda repos, serve: calls.append("fan")
    p._untested = lambda repos, deadline: calls.append("untested")
    p._drain = lambda repos: calls.append("drain")
    p.pr_flow = lambda reconcile_only=False: calls.append(("pr_flow", reconcile_only))
    p.account = lambda: calls.append("account")
    p.run()
    assert calls[0] == ("pr_flow", True)
    assert calls.index(("pr_flow", True)) < calls.index("fan")


def test_batch_pr_review_drop_parks_branches_instead_of_reopening(swarm_stack, tmp_path, monkeypatch):
    import json, os, time
    from conftest import git, lane, mkrepo, point_root
    from fixtures_land import add_worktree, make_branch, ready, train_state
    st = swarm_stack({"plain": lane()})
    root, repo = st.root, mkrepo(tmp_path / "repo")
    from swarm.core.landing import train as M
    point_root(root, M)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-q", "origin", "main")
    make_branch(repo, "aa", [("aa.txt", "aa\n")])
    add_worktree(root, repo, "aa")
    ready(root, "aa")
    head = git(repo, "rev-parse", "lane/aa-swarm")
    (root / "out" / "rv-trainpr-repo-abc.plain.log").write_text("VERDICT: drop\n")
    (root / "train.json").write_text(json.dumps({
        "branches": {"lane/aa-swarm": {"state": "tested", "base": git(repo, "rev-parse", "origin/main")}},
        "pr_batches": {os.path.realpath(str(repo)): {
            "head": "trainpr-repo-1", "pr": "12", "sha": head, "step": "review",
            "fam": "trainpr-repo-abc", "branches": ["lane/aa-swarm"],
            "wt": str(root / "work" / "trainpr-repo-1")}}}))
    calls = []
    def gh(self, r, *args):
        calls.append(args)
        if args[:2] == ("pr", "view"): return 0, '{"state":"OPEN","mergeable":"UNKNOWN"}'
        if args[:2] == ("pr", "create"): return 0, "https://github.com/x/y/pull/13"
        return 0, ""
    monkeypatch.setattr(M.Pass, "_gh", gh)
    out = M.run_tick(root=root, cfg={"auto": [], "pr_only": [str(repo)], "tests": {repo.name: "true"}}, now=time.time())
    assert not [a for a in calls if a[:2] == ("pr", "create")], out
    assert train_state(root, "lane/aa-swarm").get("state") == "parked", out
