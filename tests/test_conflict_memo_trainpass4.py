"""The train's conflict count is memoised by the commit shas it reads: a warm call runs no merge-tree, a moved tip is recomputed."""
import subprocess

import pytest

from swarm.core.landing import resolve


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"; r.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "start")
    g("checkout", "-q", "-b", "lane/a-swarm", "main"); (r / "f").write_text("2\n"); g("commit", "-qam", "a")
    g("checkout", "-q", "main"); (r / "f").write_text("3\n"); g("commit", "-qam", "m")
    return r, g


def test_warm_call_skips_merge_tree_and_moved_tip_recomputes(repo, monkeypatch):
    r, g = repo
    resolve._CONFLICTS.clear()
    first = resolve._conflict_count(str(r), "main", "lane/a-swarm"); assert first >= 1
    calls = []
    real = resolve._merge_tree
    monkeypatch.setattr(resolve, "_merge_tree", lambda *a, **k: calls.append(a) or real(*a, **k))
    assert resolve._conflict_count(str(r), "main", "lane/a-swarm") == first and calls == []
    g("checkout", "-q", "lane/a-swarm"); (r / "g").write_text("x\n"); g("add", "g"); g("commit", "-qm", "clean")
    g("checkout", "-q", "main")
    assert resolve._conflict_count(str(r), "main", "lane/a-swarm") == first and len(calls) == 1


def test_clean_merge_is_zero_and_unknown_ref_is_not_kept(repo):
    r, g = repo
    resolve._CONFLICTS.clear()
    resolve._conflict_count(str(r), "main", "lane/nope-swarm"); assert resolve._CONFLICTS == {}
    g("checkout", "-q", "-b", "lane/clean-swarm", "main"); (r / "h").write_text("y\n"); g("add", "h"); g("commit", "-qm", "h"); g("checkout", "-q", "main")
    assert resolve._conflict_count(str(r), "main", "lane/clean-swarm") == 0
    assert resolve._conflict_count(str(r), "main", "lane/clean-swarm") == 0 and len(resolve._CONFLICTS) == 1
