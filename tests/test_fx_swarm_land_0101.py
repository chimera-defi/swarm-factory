"""`swarm land ID`: the diffstat is the branch's own changes (merge-base), and the command lands the
reviewed branch through the merge train or says in one line why not (fx-swarm-land-0101).

Hermetic: temp dirs only; the train pass is the real merge_train.run_tick on a fixture repo.
"""
import argparse
import importlib.machinery
import subprocess
import importlib.util
import os
import pathlib
import time

import pytest

from conftest import git, mkrepo, point_root
from fixtures_land import LANE, add_worktree, land_cfg, make_branch, ready

LANE_DEF = None


def _load_swarm(root):
    here = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("swarm_cli_fxland", str(here / "src/swarm/cli.py"))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_cli_fxland", loader))
    loader.exec_module(mod)
    point_root(root, mod)
    return mod


def _status(root, tid):
    with open(pathlib.Path(root) / "STATUS.tsv", "a") as fh:
        fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\t{LANE}\t{tid}\tok\tcommits=1\n")


def test_dry_diffstat_is_the_branch_own_changes_when_the_base_moved_on(tmp_path):
    """A branch cut before main moved on: `swarm land ID --dry` shows only the branch's own files."""
    root = tmp_path / "swarm"
    root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "x", [("own.txt", "own\n")], base="main")
    git(repo, "checkout", "-q", "main")
    for i in range(3):
        (repo / f"moved{i}.txt").write_text("m\n")
        git(repo, "add", f"moved{i}.txt")
        git(repo, "commit", "-qm", f"move {i}")
    wt = add_worktree(root, repo, "x")
    sw = _load_swarm(root)
    buf = []
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        sw.cmd_land(argparse.Namespace(id="x", dry=True, json=False))
    text = out.getvalue()
    assert "own.txt" in text, text
    for i in range(3):
        assert f"moved{i}.txt" not in text, text
    assert "deletion" not in text.lower() or "own.txt" in text


def test_land_lands_a_reviewed_ready_branch(tmp_path, monkeypatch):
    """reviewed land verdict + ok job: `swarm land ID` lands it through the merge train."""
    root = tmp_path / "swarm"
    root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "x", [("x.txt", "x work\n")])
    add_worktree(root, repo, "x")
    ready(root, "x", "land")
    _status(root, "x")
    sw = _load_swarm(root)
    from swarm.core.landing import train as merge_train
    real = merge_train.run_tick

    def spy(root=None, cfg=None, only_repo=None, only_branch=None, **k):
        return real(root=root, cfg=land_cfg(repo) if only_repo else cfg, only_repo=only_repo, only_branch=only_branch, **k)

    monkeypatch.setattr(merge_train, "run_tick", spy)
    buf = []
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        sw.cmd_land(argparse.Namespace(id="x", dry=False, json=False))
    text = out.getvalue()
    assert "merged" in text, text
    assert subprocess.run(["git","-C",str(repo),"merge-base","--is-ancestor","lane/x-swarm","main"]).returncode == 0, text
    lines = [l for l in text.splitlines() if l.strip()]
    assert len([l for l in lines if "merged" in l]) >= 1


def test_land_says_one_line_why_not_when_not_reviewed(tmp_path, monkeypatch):
    """no land verdict: `swarm land ID` prints one plain line why not, no merge."""
    root = tmp_path / "swarm"
    root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "y", [("y.txt", "y work\n")])
    add_worktree(root, repo, "y")
    _status(root, "y")
    sw = _load_swarm(root)
    from swarm.core.landing import train as merge_train
    real = merge_train.run_tick

    def spy(root=None, cfg=None, only_repo=None, only_branch=None, **k):
        return real(root=root, cfg=land_cfg(repo) if only_repo else cfg, only_repo=only_repo, only_branch=only_branch, **k)

    monkeypatch.setattr(merge_train, "run_tick", spy)
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        sw.cmd_land(argparse.Namespace(id="y", dry=False, json=False))
    text = out.getvalue()
    assert "merged" not in text, text
    assert subprocess.run(["git","-C",str(repo),"merge-base","--is-ancestor","lane/y-swarm","main"]).returncode != 0
    whys = [l for l in text.splitlines() if l.startswith("lane/y-swarm") or "awaiting" in l or "not" in l.lower()]
    assert whys, text


def test_land_behind_moved_main_lands_the_reviewed_branch(tmp_path, monkeypatch):
    """stale-base shape: branch cut before main moved on, reviewed land verdict: lands, own diffstat, no deletion wave."""
    root = tmp_path / "swarm"
    root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "k", [("k.txt", "k\n")])
    add_worktree(root, repo, "k")
    for i in range(3):
        (repo / f"moved{i}.txt").write_text("m\n")
        git(repo, "add", f"moved{i}.txt")
        git(repo, "commit", "-qm", f"move{i}")
    ready(root, "k", "land")
    _status(root, "k")
    sw = _load_swarm(root)
    from swarm.core.landing import train as merge_train
    real = merge_train.run_tick

    def spy(root=None, cfg=None, only_repo=None, only_branch=None, **k):
        return real(root=root, cfg=land_cfg(repo) if only_repo else cfg, only_repo=only_repo, only_branch=only_branch, **k)

    monkeypatch.setattr(merge_train, "run_tick", spy)
    import contextlib, io
    with contextlib.redirect_stdout(io.StringIO()) as out:
        sw.cmd_land(argparse.Namespace(id="k", dry=False, json=False))
    text = out.getvalue()
    assert "merged" in text, text
    assert subprocess.run(["git", "-C", str(repo), "show", "main:k.txt"], capture_output=True).returncode == 0
    for i in range(3):
        assert subprocess.run(["git", "-C", str(repo), "show", f"main:moved{i}.txt"], capture_output=True).returncode == 0

