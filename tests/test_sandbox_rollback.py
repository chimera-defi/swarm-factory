# merged from test_sandbox_rollback_839.py
"""Sandbox patch collection must never silently revert newer main commits."""
import pathlib
import subprocess

import pytest


def _git(repo: pathlib.Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return r.stdout.strip()


def _run_safe_diff(repo: pathlib.Path, base_sha: str, patch_file: pathlib.Path) -> subprocess.CompletedProcess:
    base_file = patch_file.with_suffix(".base")
    base_file.write_text(base_sha + "\n")
    only = "-- . ':(exclude)*.egg-info' ':(exclude)node_modules' ':(exclude).venv' ':(exclude)__pycache__' ':(exclude)*.pyc' ':(exclude).pytest_cache'"
    script = (
        f'set -e; base=$(cat "{base_file}"); '
        f'if git merge-base --is-ancestor "$base" HEAD 2>/dev/null; then '
        f'git diff --cached --binary "$base" {only} > "{patch_file}"; '
        f'else box=$(git commit-tree "$(git write-tree)" -p HEAD -m wip) && '
        f't=$(git merge-tree --write-tree "$base" "$box") && '
        f'git diff --binary "$base" "$t" {only} > "{patch_file}"; fi'
    )
    return subprocess.run(["bash", "-c", script], cwd=repo, capture_output=True, text=True)


def test_stale_base_checkout_does_not_revert_newer_main(tmp_path):
    """M1->M2 touches F; lane forks at M1; job at M2 does checkout -B job lane + commits R: F untouched, lane+R in patch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.email", "s@s")
    _git(repo, "config", "user.name", "s")
    (repo / "F").write_text("a\nb\nc\n")
    (repo / "G").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "M1")

    _git(repo, "checkout", "-qb", "lane")
    (repo / "L").write_text("work\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "lane")

    _git(repo, "checkout", "-q", "main")
    (repo / "F").write_text("FIX\nb\nc\n")
    _git(repo, "commit", "-qam", "M2")
    m2 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-qB", "job", m2)
    _git(repo, "checkout", "-qB", "job", "lane")
    (repo / "R").write_text("review\n")
    _git(repo, "add", "-A")

    patch = tmp_path / "out.patch"
    res = _run_safe_diff(repo, m2, patch)
    assert res.returncode == 0, res.stderr
    text = patch.read_text()
    assert "a/F" not in text and "b/F" not in text, "F must NOT be reverted in patch"
    assert "b/L" in text and "b/R" in text, "lane work and review work must be in patch"


def test_stale_base_conflict_fails_closed_with_no_patch(tmp_path):
    """When lane conflicts with M2 on F, merge-tree fails closed and emits no patch."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-qb", "main")
    _git(repo, "config", "user.email", "s@s")
    _git(repo, "config", "user.name", "s")
    (repo / "F").write_text("a\nb\nc\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "M1")

    _git(repo, "checkout", "-qb", "lane")
    (repo / "F").write_text("lane\nb\nc\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "lane")

    _git(repo, "checkout", "-q", "main")
    (repo / "F").write_text("FIX\nb\nc\n")
    _git(repo, "commit", "-qam", "M2")
    m2 = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-qB", "job", "lane")
    (repo / "R").write_text("review\n")
    _git(repo, "add", "-A")

    patch = tmp_path / "out.patch"
    res = _run_safe_diff(repo, m2, patch)
    assert res.returncode != 0
    assert not patch.exists() or patch.read_text() == ""


def test_sandbox_py_uses_merge_tree_guard():
    src = (pathlib.Path(__file__).resolve().parents[1] / "src" / "swarm" / "boxes" / "job.py").read_text()
    assert "git merge-base --is-ancestor" in src
    assert "git merge-tree --write-tree" in src
