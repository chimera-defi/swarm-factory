# merged from test_hostpath_private_fail_1228.py
"""A where: host privacy: private brief naming host paths its jailed job user cannot read fails before start."""
import argparse
import os
import time

import pytest

from conftest import lane, mkrepo


def test_add_and_lint_reject_unreadable_host_path_1228(swarm_stack, tmp_path):
    st = swarm_stack({"free": lane()})
    from swarm import cli as sw
    sw.ROOT = st.root
    repo = mkrepo(tmp_path / "repo")
    text = (f"cwd: {repo}\nlane: free\nwhere: host\nprivacy: private\n"
            "Read ~/.claude/projects and summarize the transcripts.\n")
    f = tmp_path / "privhost.md"
    f.write_text(text)
    ns = argparse.Namespace(file=str(f), id="privhost", repo=None, task=None, lane=None, where=None,
                            run=None, model=None, by=None, replace=None, priority=None)
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(ns)
    msg = str(e.value)
    assert "unreadable host path" in msg and ".claude/projects" in msg, msg
    assert not (st.root / "queue" / "privhost.md").exists()
    with pytest.raises(SystemExit) as e:
        sw.cmd_lint(argparse.Namespace(file=str(f)))
    assert ".claude/projects" in str(e.value)


def test_take_parks_unreadable_private_host_path_1228(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"free": lane()})
    T, run = st.root, st.load("run")
    monkeypatch.setattr(run, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(run._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")
    f = T / "queue" / "privhost.md"
    f.write_text(f"cwd: {repo}\nlane: free\nwhere: host\nprivacy: private\n"
                 "Read ~/.claude/projects and summarize the transcripts.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert run.take("free") is None
    assert not list((T / "queue").iterdir())
    assert (T / "queue-parked" / "privhost.md").exists()
    rows = [l.split("\t") for l in (T / "STATUS.tsv").read_text().splitlines() if l]
    bad = [r for r in rows if r[2] == "privhost" and r[3] == "bad brief"]
    assert bad and ".claude/projects" in bad[-1][4], rows


def test_unreadable_host_path_bounce_is_not_cwd_missing_fb76b41():
    """The refusal says 'sees only its cwd'; it must not be filed as cwd_missing (fb-76b41b)."""
    from swarm import cli as sw
    msg = "unreadable host path for where: host with privacy: private (jailed job user sees only its cwd): /srv/x/.claude/projects"
    assert sw.bounce_reason([msg]) == "unreadable_host_path"
    assert sw.BRIEF_FIX["unreadable_host_path"]
