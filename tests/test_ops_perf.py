# merged from test_perf_ops_1229_groom.py
"""ops duty CPU cuts keep the same answers."""
from conftest import git, mkrepo


def test_groom_repos_reads_worktree_git_files_and_branch_without_git(tmp_path):
    from swarm.core import state
    root = tmp_path / "root"; (root / "work").mkdir(parents=True)
    repo = mkrepo(tmp_path / "repo")
    wt = root / "work" / "wt1"
    git(repo, "worktree", "add", "-q", "-b", "lane/wt1-swarm", str(wt))
    env = type("E", (), {"_gr": lambda *a, **k: (_ for _ in ()).throw(AssertionError("no git per worktree")),
                         "land_ready": type("L", (), {"listed_repos": staticmethod(lambda cfg, root: [repo])})()})()
    got = state._groom_repos(root, {}, env=env)
    assert str(repo) in got["repo"]
    assert state._wt_branch(wt) == "lane/wt1-swarm"


def test_groom_unreviewed_runs_inside_a_ref_pass(tmp_path, monkeypatch):
    from swarm.core import state
    from swarm.core.landing import proof as lp
    seen = []
    def body(st, now=None, *, env):
        seen.append(lp.pass_active()); return "ok"
    monkeypatch.setattr(state, "_groom_unreviewed", body)
    env = type("E", (), {"land_ready": type("L", (), {"lp": lp})()})()
    assert state.groom_unreviewed({}, env=env) == "ok" and seen == [True]

# merged from test_perf_ops_1229_landing.py
"""ops duty CPU cuts keep the same answers."""
import time

from conftest import git as _perfops1229landing_git, mkrepo as _perfops1229landing_mkrepo


def test_landing_reject_with_no_reject_facts_skips_patch_ids(tmp_path, monkeypatch):
    from swarm.core.landing import reject as R
    repo = _perfops1229landing_mkrepo(tmp_path / "repo")
    _perfops1229landing_git(repo, "checkout", "-q", "-b", "lane/x-swarm")
    (repo / "x.txt").write_text("x\n"); _perfops1229landing_git(repo, "add", "x.txt"); _perfops1229landing_git(repo, "commit", "-qm", "x")
    _perfops1229landing_git(repo, "checkout", "-q", "main")
    tip = _perfops1229landing_git(repo, "rev-parse", "lane/x-swarm").strip()
    facts = type("F", (), {"requeued": lambda self, b: False, "drop_why": lambda self, b: "",
                           "gh_ok": False, "reverts": set(), "revert_ids": set(), "drop_ids": set(), "closed": set()})()
    monkeypatch.setattr(R, "_facts", lambda root, repo, main: facts)
    monkeypatch.setattr(R, "branch_ids", lambda *a: (_ for _ in ()).throw(AssertionError("branch_ids must be skipped")))
    assert R.rejected(tmp_path, str(repo), "lane/x-swarm", "main", tip=tip) == (False, "")


def test_landing_run_opens_one_ref_pass(tmp_path, monkeypatch):
    from swarm.addons import land_share as L
    from swarm.core.landing import proof as lp
    seen = []
    monkeypatch.setattr(L, "tested", lambda root, now: seen.append(lp.pass_active()) or {"counts": {}})
    monkeypatch.setattr(L, "collect", lambda root, now, scan, seen_: ({}, {}, []))
    monkeypatch.setattr(L, "rows", lambda *a: [])
    monkeypatch.setattr(L, "discarded_tokens", lambda *a: {})
    monkeypatch.setattr(L, "lanes", lambda *a: {})
    monkeypatch.setattr(L, "report", lambda *a: "h\nline")
    monkeypatch.setattr(L, "done", lambda *a: "")
    line, slow = L.run(root=tmp_path, now=time.time(), add=None)
    assert seen == [True] and "owners" in line and slow == {}
