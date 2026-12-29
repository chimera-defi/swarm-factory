"""ASKS 1113: ops duty CPU cuts keep the same answers."""
import time

from conftest import git, mkrepo


def test_landing_reject_with_no_reject_facts_skips_patch_ids(tmp_path, monkeypatch):
    from swarm.core.landing import reject as R
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/x-swarm")
    (repo / "x.txt").write_text("x\n"); git(repo, "add", "x.txt"); git(repo, "commit", "-qm", "x")
    git(repo, "checkout", "-q", "main")
    tip = git(repo, "rev-parse", "lane/x-swarm").strip()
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
