"""A finished job's work folder goes at once when the tree is clean and its HEAD is on its branch; the branch keeps the commits,
a retry recreates the folder from the branch, and dirty or unbranched work stays."""
import pathlib
import time

from conftest import git, lane, mkrepo, point_root
from fixtures_retry import boot, fake_opencode, put_brief, status_rows, worker_once

LANES = {"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")}


def test_finished_job_removes_its_worktree_and_keeps_the_branch_commits(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo ok > feat.txt && git add feat.txt && git commit -qm feat && echo done")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "work", repo, "Add feat.txt and commit it.")
    worker_once(run, root, "laneA")
    wt = root / "work" / "work"
    assert not wt.exists(), "the finished work folder is gone at once"
    assert git(repo, "log", "-1", "--format=%s", "lane/work-swarm").strip() == "feat"
    assert git(repo, "show", "lane/work-swarm:feat.txt").strip() == "ok"
    cont = {"id": "work-cont", "cwd": str(repo), "brief": "Continue work.", "opts": {}}
    cwd, tree = run.worktree(cont)
    assert tree and tree[1].is_dir() and tree[1] != wt, "a retry recreates the folder from the branch"
    assert git(tree[1], "show", "HEAD:feat.txt").strip() == "ok"
    assert git(tree[1], "rev-parse", "HEAD").strip() == git(repo, "rev-parse", "lane/work-swarm").strip()


def test_release_keeps_dirty_and_unbranched_work(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    wt = root / "work" / "dirty"
    git(repo, "worktree", "add", "-q", "-b", "lane/dirty-swarm", str(wt))
    (wt / "wip.txt").write_text("partial\n")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/dirty-swarm") is False
    assert wt.is_dir() and (wt / "wip.txt").exists(), "uncommitted work must stay"
    git(wt, "add", "wip.txt"); git(wt, "commit", "-qm", "wip")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/other-swarm") is False, "commits must be on the named branch"
    assert wt.is_dir()
    git(wt, "checkout", "-q", "--detach")
    (wt / "loose.txt").write_text("unbranched\n"); git(wt, "add", "loose.txt"); git(wt, "commit", "-qm", "loose")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/dirty-swarm") is False, "unbranched commit must stay"
    assert wt.is_dir() and git(repo, "rev-parse", "lane/dirty-swarm").strip() != git(wt, "rev-parse", "HEAD").strip()
    git(wt, "checkout", "-q", "lane/dirty-swarm")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/dirty-swarm") is True
    assert not wt.exists() and git(repo, "rev-parse", "lane/dirty-swarm").strip() != base


def test_release_removes_ignored_files_but_keeps_untracked_work(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".venv/\n")
    git(repo, "add", ".gitignore"); git(repo, "commit", "-qm", "ignore")
    wt = root / "work" / "ignored"
    git(repo, "worktree", "add", "-q", "-b", "lane/ignored-swarm", str(wt))
    (wt / ".venv").mkdir(); (wt / ".venv" / "pyvenv.cfg").write_text("home = x\n")
    (wt / "note.txt").write_text("unsaved\n")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/ignored-swarm") is False, "untracked work must stay"
    assert wt.is_dir() and (wt / "note.txt").exists()
    (wt / "note.txt").unlink()
    assert run.release_finished_worktree(str(repo), str(wt), "lane/ignored-swarm") is True
    assert not wt.exists(), "a clean tree with only ignored build files goes too"
    assert git(repo, "show", "lane/ignored-swarm:.gitignore").strip() == ".venv/"


def test_release_keeps_ignored_job_result(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    (repo / ".gitignore").write_text("reports/\n.venv/\n")
    git(repo, "add", ".gitignore"); git(repo, "commit", "-qm", "ignore")
    wt = root / "work" / "ignored-result"
    git(repo, "worktree", "add", "-q", "-b", "lane/ignored-result-swarm", str(wt))
    (wt / "reports").mkdir(); (wt / "reports" / "result.md").write_text("VERDICT: land\n")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/ignored-result-swarm") is False, "an ignored result file is uncommitted work"
    assert wt.is_dir() and (wt / "reports" / "result.md").exists()
    (wt / "reports" / "result.md").unlink(); (wt / "reports").rmdir()
    (wt / ".venv").mkdir(); (wt / ".venv" / "pyvenv.cfg").write_text("home = x\n")
    assert run.release_finished_worktree(str(repo), str(wt), "lane/ignored-result-swarm") is True


def test_finished_job_with_ignored_report_result_keeps_its_worktree(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "mkdir -p reports && echo 'VERDICT: land' > reports/result.md && echo ok > a.txt && git add a.txt && git commit -qm feat && echo done")
    repo = mkrepo(tmp_path / "repo")
    (repo / ".gitignore").write_text("/*\n!/a.txt\n!/.gitignore\n")
    git(repo, "add", ".gitignore"); git(repo, "commit", "-qm", "ignore")
    put_brief(root / "queue", "work", repo, "Write reports/result.md and commit a.txt.", extra="output: reports/result.md\n")
    worker_once(run, root, "laneA")
    wt = root / "work" / "work"
    assert wt.is_dir() and (wt / "reports" / "result.md").exists(), "an ignored report result survives the job end"
    assert git(repo, "show", "lane/work-swarm:a.txt").strip() == "ok"


def test_nochange_job_with_ignored_report_result_keeps_its_worktree(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "mkdir -p reports && echo 'VERDICT: land' > reports/result.md && echo done")
    repo = mkrepo(tmp_path / "repo")
    (repo / ".gitignore").write_text("/*\n!/a.txt\n!/.gitignore\n")
    git(repo, "add", ".gitignore"); git(repo, "commit", "-qm", "ignore")
    put_brief(root / "queue", "work", repo, "Write reports/result.md.", extra="output: reports/result.md\n")
    worker_once(run, root, "laneA")
    wt = root / "work" / "work"
    assert wt.is_dir() and (wt / "reports" / "result.md").exists(), "a no-change job's ignored report result survives"


def test_review_queued_with_cwd_at_removed_worktree_still_runs(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack(LANES)
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, 'b=$(git symbolic-ref --short HEAD)\ncase "$b" in lane/rv-*) echo "VERDICT: land" ;; *) echo ok > feat.txt && git add feat.txt && git commit -qm feat ;; esac')
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "work", repo, "Add feat.txt and commit it.")
    worker_once(run, root, "laneA")
    wt = root / "work" / "work"
    assert not wt.exists()
    rv = root / "queue" / "rv-work.md"
    assert rv.exists() and f"cwd: {wt}\n" in rv.read_text(), "the queued review's cwd was the just-removed work folder"
    worker_once(run, root, "laneA")
    rows = status_rows(run)
    assert any(len(c) > 3 and c[2] == "rv-work" and c[3] == "reviewed" for c in rows), rows
