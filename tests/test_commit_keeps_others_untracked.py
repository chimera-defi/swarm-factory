"""A job's branch holds only its own changes: untracked files that predate the job, unchanged, never ride into its commit."""
import hashlib, subprocess


def _g(repo, *a, check=True):
    r = subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)
    if check and r.returncode: raise RuntimeError(r.stderr[-300:])
    return r.stdout.strip()


def test_commit_all_skips_unchanged_pre_existing_untracked_files(tmp_path):
    from swarm.core import execute
    repo = tmp_path / "repo"; repo.mkdir()
    _g(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n"); _g(repo, "add", "a.txt"); _g(repo, "commit", "-qm", "start")
    head = _g(repo, "rev-parse", "HEAD")
    dirt = repo / "others" / "dirt.txt"; dirt.parent.mkdir(); dirt.write_text("not mine\n")
    mine = repo / "mod.txt"; mine.write_text("old\n")
    pre = {"others/dirt.txt": hashlib.sha1(dirt.read_bytes()).hexdigest(),
           "mod.txt": hashlib.sha1(b"old\n").hexdigest()}
    task = {"brief": "fix it", "untracked0": pre}
    (repo / "new.txt").write_text("mine\n")
    mine.write_text("changed by the job\n")   # edited: no longer unchanged, it belongs to the branch
    staged = repo / "report.md"; staged.write_text("kept staged\n"); _g(repo, "add", "report.md")
    execute.commit_all(str(repo), task, "sandbox result of j")
    assert _g(repo, "rev-parse", "HEAD") != head
    tree = _g(repo, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert "new.txt" in tree and "mod.txt" in tree and "report.md" in tree, tree
    assert "others/dirt.txt" not in tree, "the pre-existing untracked file rode into the branch"
    assert dirt.read_text() == "not mine\n"
    assert "?? others/dirt.txt" in _g(repo, "status", "--porcelain", "-uall").splitlines()


def test_commit_all_leaves_an_unchanged_pre_existing_file_out_even_when_it_would_commit(tmp_path):
    from swarm.core import execute
    repo = tmp_path / "repo2"; repo.mkdir()
    _g(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n"); _g(repo, "add", "a.txt"); _g(repo, "commit", "-qm", "start")
    f = repo / "shared.txt"; f.write_text("before\n")
    (repo / "job.txt").write_text("job\n")
    execute.commit_all(str(repo), {"brief": "x", "untracked0": {"shared.txt": hashlib.sha1(b"before\n").hexdigest()}}, "wip")
    assert sorted(_g(repo, "ls-tree", "-r", "--name-only", "HEAD").split()) == ["a.txt", "job.txt"], "unchanged shared.txt must stay out"
    f.write_text("edited by the job\n")
    execute.commit_all(str(repo), {"brief": "x", "untracked0": {"shared.txt": hashlib.sha1(b"before\n").hexdigest()}}, "wip2")
    assert "shared.txt" in _g(repo, "ls-tree", "-r", "--name-only", "HEAD").split()


def test_commit_all_with_nothing_staged_is_a_no_op(tmp_path):
    from swarm.core import execute
    repo = tmp_path / "repo3"; repo.mkdir()
    _g(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n"); _g(repo, "add", "a.txt"); _g(repo, "commit", "-qm", "start")
    head = _g(repo, "rev-parse", "HEAD")
    kept = repo / "kept.txt"; kept.write_text("pre\n")
    log = repo / "hooks.log"
    (repo / ".git/hooks/pre-commit").write_text(f"#!/bin/sh\necho hook ran >> {log}\nexit 1\n")
    import os as _os; _os.chmod(repo / ".git/hooks/pre-commit", 0o755)
    execute.commit_all(str(repo), {"brief": "x", "untracked0": {"kept.txt": hashlib.sha1(b"pre\n").hexdigest()}}, "nothing here")
    assert _g(repo, "rev-parse", "HEAD") == head, "an empty staged set must not commit"
    assert not log.exists(), "no hooks run for an empty staged set"
    assert kept.read_text() == "pre\n" and "?? kept.txt" in _g(repo, "status", "--porcelain", "-z", "-uall").split("\0")


def test_save_wip_ignores_an_unchanged_pre_existing_non_ascii_untracked_file(swarm_stack, tmp_path, fake_bin, monkeypatch):
    import hashlib as _hl
    from conftest import git, lane, mkrepo
    from fixtures_retry import boot
    stack = swarm_stack({"free": lane(time_limit_s=60)})
    root, run = boot(stack, fake_bin)
    monkeypatch.setattr(run, "_post_stuck", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(run._execute, "_post_stuck", lambda *a, **k: None, raising=False)
    repo = mkrepo(tmp_path / "repo")
    wt = root / "work" / "t-na"
    git(repo, "worktree", "add", "-q", "-b", "lane/t-na-swarm", str(wt))
    pre = wt / "café.txt"; pre.write_text("before\n")
    base = git(repo, "rev-parse", "HEAD").strip()
    task = {"id": "t-na", "cwd": str(repo), "brief": "x", "opts": {},
            "untracked0": {"café.txt": _hl.sha1(b"before\n").hexdigest()}, "file": root / "taken" / "t-na.md"}
    run.save_wip("free", task, (str(repo), str(wt), "lane/t-na-swarm", base), "timed out, continue")
    assert git(wt, "rev-parse", "HEAD").strip() == base, "nothing of the job's own changed: no WIP commit"
    assert not (root / "queue" / "t-na-cont.md").exists(), "no continuation for a clean worktree"
    assert pre.read_text() == "before\n"
    assert any(r.endswith("café.txt") for r in git(wt, "status", "--porcelain", "-z", "-uall").split("\0"))


def test_commit_all_unstages_an_unchanged_pre_existing_file_the_job_staged(tmp_path):
    from swarm.core import execute
    repo = tmp_path / "repo4"; repo.mkdir()
    _g(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n"); _g(repo, "add", "a.txt"); _g(repo, "commit", "-qm", "start")
    dirt = repo / "dirt.txt"; dirt.write_text("before\n")
    (repo / "job.txt").write_text("job\n")
    _g(repo, "add", "dirt.txt", "job.txt")
    execute.commit_all(str(repo), {"brief": "x", "untracked0": {"dirt.txt": hashlib.sha1(b"before\n").hexdigest()}}, "msg")
    assert sorted(_g(repo, "ls-tree", "-r", "--name-only", "HEAD").split()) == ["a.txt", "job.txt"]
    assert dirt.read_text() == "before\n"
    assert "?? dirt.txt" in _g(repo, "status", "--porcelain", "-z", "-uall").split("\0")
