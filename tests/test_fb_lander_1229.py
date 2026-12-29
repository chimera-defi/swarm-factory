"""Feedback rows of 1229 (lander): an unpushed cwd warns at add; box job commits leave tool state out."""
import subprocess

from conftest import git, mkrepo
from test_add_intake_guards import _add, _brief, _cli
from swarm.boxes import job


def test_add_warns_when_cwd_head_has_commits_not_on_any_remote(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    _add(sw, tmp_path, "unpushed", _brief(repo, "Change one line and run the narrow test.\n"))
    err = capsys.readouterr().err
    assert "not on any remote" in err and str(repo) in err
    assert (st.root / "queue" / "unpushed.md").exists()


def test_box_commit_staging_leaves_hyperframes_cache_out(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / ".hyperframes").mkdir()
    (repo / ".hyperframes" / "history.json").write_text("{}\n")
    (repo / "app.py").write_text("print(1)\n")
    subprocess.run(f"git add -A {job.EXCL}", shell=True, cwd=repo, check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=repo, capture_output=True, text=True).stdout.split()
    assert staged == ["app.py"]


def test_worktree_line_asks_each_pass_claim_to_name_its_test_and_gap(monkeypatch):
    from types import SimpleNamespace
    from swarm.core import gates
    monkeypatch.setattr(gates, "_run", SimpleNamespace(base=lambda t: t))
    line = gates.frame_context("/repo", ("/repo", "/wt", "lane/x-swarm"))
    assert "Each PASS claim in your report names the test that showed it and what that test does NOT cover." in line
