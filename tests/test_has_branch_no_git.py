"""repair_cwd runs for every queued brief under start_lock: the branch check must not spawn git."""
import subprocess

from swarm.core import brief


def test_linked_worktree_branches_read_from_disk(tmp_path, monkeypatch):
    repo, wt = tmp_path / "repo", tmp_path / "wt"
    def git(*a): subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git("commit", "-q", "--allow-empty", "-m", "x")
    git("branch", "lane/loose")
    git("update-ref", "refs/archive/lane/packed", "HEAD")
    git("pack-refs", "--all")
    git("branch", "lane/loose2")
    git("worktree", "add", "-q", "--detach", str(wt))
    monkeypatch.setattr(brief, "_git_text", lambda *a: (_ for _ in ()).throw(AssertionError("spawned git")))
    for d in (repo, wt):
        packed = {}
        assert all(brief._has_branch(str(d), b, packed) for b in ("lane/loose", "lane/packed", "lane/loose2"))
        assert not brief._has_branch(str(d), "lane/none", packed)
