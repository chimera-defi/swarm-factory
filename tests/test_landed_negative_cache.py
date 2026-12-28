"""A complete not-landed proof is cached by repo, branch tip and main sha; positives and errors are not cached."""
import json

from conftest import git, mkrepo
from swarm.core.landing import proof as P


def _repo(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("work\n")
    git(repo, "add", "f.txt"); git(repo, "commit", "-qm", "work")
    git(repo, "checkout", "-q", "main")
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    main = git(repo, "rev-parse", "main").strip()
    return repo, tip, main


def _clear_memo(tmp_path):
    for name in dir(P):
        if name != "_copied_result":
            fn = getattr(P, name)
            if callable(fn) and hasattr(fn, "cache_clear"):
                fn.cache_clear()


def _spy_run(monkeypatch):
    calls, real = [], P._run
    def run(repo, *a):
        calls.append(a)
        return real(repo, *a)
    monkeypatch.setattr(P, "_run", run)
    return calls


def _proof_calls(calls):
    return [a for a in calls if any(x in a for x in ("rev-list", "merge-base", "log", "cherry", "--numstat"))]


def test_second_pass_with_same_tip_and_main_runs_no_git_proof(tmp_path, monkeypatch):
    repo, tip, main = _repo(tmp_path); root = tmp_path / "root"
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    _clear_memo(tmp_path)
    calls = _spy_run(monkeypatch)
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    assert _proof_calls(calls) == [], calls


def test_a_moved_main_or_tip_re_proves(tmp_path, monkeypatch):
    repo, tip, main = _repo(tmp_path); root = tmp_path / "root"
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    _clear_memo(tmp_path)
    calls = _spy_run(monkeypatch)
    (repo / "m.txt").write_text("main\n"); git(repo, "add", "m.txt"); git(repo, "commit", "-qm", "main moves")
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    assert _proof_calls(calls), "a moved main must re-prove"
    moved_main = git(repo, "rev-parse", "main").strip()
    assert moved_main != main

    git(repo, "checkout", "-q", "lane/foo-swarm")
    (repo / "f.txt").write_text("more\n"); git(repo, "add", "f.txt"); git(repo, "commit", "-qm", "work more")
    git(repo, "checkout", "-q", "main")
    moved_tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    monkeypatch.undo(); _clear_memo(tmp_path)
    calls = _spy_run(monkeypatch)
    assert P.landed_trio(root, repo, "lane/foo-swarm", moved_tip, "main")[2] == ""
    assert _proof_calls(calls), "a moved tip must re-prove"
    assert moved_tip != tip


def test_a_positive_landing_is_never_cached(tmp_path):
    repo, tip, main = _repo(tmp_path); root = tmp_path / "root"
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "lane/foo-swarm")
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2]
    neg = json.loads((root / P._NEG_FILE).read_text()) if (root / P._NEG_FILE).exists() else {}
    assert not any(str(tip) in k for k in neg), neg


def test_an_incomplete_git_answer_is_not_cached(tmp_path, monkeypatch):
    repo, tip, main = _repo(tmp_path); root = tmp_path / "root"
    monkeypatch.setattr(P, "_copied_result", lambda *a: ("", False))
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    assert not (root / P._NEG_FILE).exists() or not json.loads((root / P._NEG_FILE).read_text())
    monkeypatch.undo(); _clear_memo(tmp_path)
    calls = _spy_run(monkeypatch)
    assert P.landed_trio(root, repo, "lane/foo-swarm", tip, "main")[2] == ""
    assert _proof_calls(calls), "an error result must be re-proved on the next pass"
