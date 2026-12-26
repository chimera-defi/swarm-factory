from types import SimpleNamespace

from swarm.core import queue


def test_add_brief_refuses_unowned_cwd_including_reviews():
    added = []
    R = {"repos": {"unowned": ["old"]}}
    env = SimpleNamespace(DRY=False, sw=SimpleNamespace(load=lambda: R), routing=SimpleNamespace(redact=lambda t, r: t),
                          swarm=lambda *a: (added.append(a[1].rsplit("/", 1)[-1][:-3]) or 0, ""), _queued=[])
    for bid, cwd, want in [("fx-a", "/w/old", False), ("fx-b", "/w/old/sub/", False), ("fx-c", "/w/new", True),
                           ("fx-d", "/w/older", True), ("rv-e", "/w/old", False), ("rv2-f", "/w/old", False)]:
        assert queue.add_brief(bid, f"cwd: {cwd}\nlane: any\ntask\n", env=env) is want, bid
    assert queue.add_brief("fx-crlf", "cwd: /w/old\r\nlane: any\r\ntask\r\n", env=env) is False
    assert added == env._queued == ["fx-c", "fx-d"]


def test_unowned_check_resolves_a_worktree_under_another_folder_name(tmp_path):
    from conftest import git, mkrepo
    repo = mkrepo(tmp_path / "mono-repo")
    wt = tmp_path / "wt-demo"
    git(repo, "worktree", "add", "-q", "-b", "lane/x", str(wt))
    R = {"repos": {"unowned": ["mono-repo"]}}
    added = []
    env = SimpleNamespace(DRY=False, sw=SimpleNamespace(load=lambda: R), routing=SimpleNamespace(redact=lambda t, r: t),
                          swarm=lambda *a: (added.append(a[1].rsplit("/", 1)[-1][:-3]) or 0, ""), _queued=[])
    assert queue.add_brief("fx-wt", f"cwd: {wt}\nlane: any\ntask\n", env=env) is False
    assert not added


def test_bounded_refuses_unowned_worktree_under_another_folder_name(tmp_path):
    from conftest import git, mkrepo
    repo = mkrepo(tmp_path / "mono-repo")
    wt = tmp_path / "wt-demo"
    git(repo, "worktree", "add", "-q", "-b", "lane/x", str(wt))
    R = {"repos": {"unowned": ["mono-repo"]}}
    env = SimpleNamespace(repo_of=lambda text: str(wt), sw=SimpleNamespace(load=lambda: R))
    assert queue.bounded("731", "title", "pytest test_x.py", "row 731", env=env) == (None, "unowned repo")
