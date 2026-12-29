"""ASKS 1113: ops duty CPU cuts keep the same answers."""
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
