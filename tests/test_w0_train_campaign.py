"""Wave 0: a queued resolver never holds the repo slot (and stale ones are dropped), and campaign.plan
survives a repo with no configured test command."""
import os
import pathlib
import time

import pytest

from conftest import git, lane, mkrepo, point_root
from swarm.core.landing import resolve, train as M
from swarm import cli as swarm_cli

campaign = swarm_cli._campaign


def _root(tmp_path):
    root = tmp_path / "swarm"
    for d in ("queue", "taken", "done", "queue-merged", "queue-parked", "out", "work"):
        (root / d).mkdir(parents=True)
    (root / "STATUS.tsv").write_text("")
    return root


def _brief(root, place, tid, text):
    p = root / place / f"{tid}.md"
    p.write_text(text)
    return p


def test_campaign_status_takes_the_latest_row_of_a_base(tmp_path):
    root = _root(tmp_path)
    (root / "STATUS.tsv").write_text("".join(f"10:0{i}Z\tlane\t{t}\t{s}\t-\n" for i, (t, s) in enumerate(
        [("x", "queued"), ("x-cont", "queued"), ("x", "ok")])))
    assert campaign.status(root)[1]["x"][3] == "ok"


def _repo_with_branch(tmp_path, branch="lane/x-swarm"):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-qb", branch)
    (repo / "a.txt").write_text("branch work\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "branch work")
    git(repo, "checkout", "-q", "main")
    return repo


def test_queued_resolver_expires_and_a_landed_target_is_dropped(tmp_path):
    root, repo = _root(tmp_path), _repo_with_branch(tmp_path)
    rb = _brief(root, "queue", "rb-repo-x",
                f"cwd: {repo}\nlane: any\nresolve conflicts of lane/x-swarm onto main, keep both intents\n")
    res = _brief(root, "queue", "res-y",
                 f"cwd: {repo}\nlane: any\nResolve the rebase conflict of lane/y-swarm onto main.\n")
    # Unstarted queued resolver never blocks train lock (queued=False), only dedups rapid buys (queued=True, <10m)
    assert M._resolver_live(root, repo, repo.name) is False
    assert M._resolver_live(root, repo, repo.name, queued=True) is True
    # Once past the 10-min grace window without starting, unstarted queued resolvers stop blocking even with queued=True
    future = rb.stat().st_mtime + resolve.RESOLVER_QUEUE_GRACE_S + 10
    assert M._resolver_live(root, repo, repo.name, queued=True, now=future) is False
    assert rb.exists() and res.exists(), "an unstarted resolver for an open target stays queued"
    # Batched resolver with 1 landed + 1 open branch must NOT be dropped
    rbb = _brief(root, "queue", "rbb-repo-batch",
                 f"cwd: {repo}\nlane: any\n1. lane/x-swarm onto main\n2. lane/y-swarm onto main\n")
    git(repo, "merge", "--no-ff", "-qm", "merge x", "lane/x-swarm")
    assert M._resolver_live(root, repo, repo.name, queued=True, now=future) is False
    assert not rb.exists() and (root / "done" / rb.name).exists(), "a landed target drops its queued resolver"
    assert res.exists(), "another branch's resolver is untouched"
    assert rbb.exists(), "batched resolver with an open branch must not be dropped"
    rows = (root / "STATUS.tsv").read_text().splitlines()
    assert any("\tdropped\t" in r and "landed:" in r for r in rows), rows


def test_running_resolver_in_taken_holds_the_slot(tmp_path):
    root, repo = _root(tmp_path), _repo_with_branch(tmp_path)
    _brief(root, "taken", "res-y",
           f"cwd: {repo}\nlane: any\nResolve the rebase conflict of lane/y-swarm onto main.\n")
    _brief(root, "queue", "rb-repo-x",
           f"cwd: {repo}\nlane: any\nresolve conflicts of lane/x-swarm onto main, keep both intents\n")
    assert M._resolver_live(root, repo, repo.name) is True


def test_resolver_live_isolates_repo_prefixes_and_running_vs_queued(tmp_path):
    from swarm.core.landing import resolve
    root = _root(tmp_path)
    foo, foo_bar = mkrepo(tmp_path / "foo"), mkrepo(tmp_path / "foo-bar")
    wt_fb = root / "work" / "train-foo-bar"
    wt_fb.mkdir(parents=True)
    _brief(root, "taken", "rb-fb", f"cwd: {wt_fb}\nlane: any\nresolve conflicts of lane/b-swarm onto main\n")
    assert resolve._resolver_live(root, foo, "foo") is False
    assert resolve._resolver_live(root, foo_bar, "foo-bar") is True
    q = _brief(root, "queue", "rb-foo", f"cwd: {foo}\nlane: any\nresolve conflicts of lane/a-swarm onto main\n")
    assert resolve._resolver_live(root, foo, "foo") is False
    assert resolve._resolver_live(root, foo, "foo", queued=True) is True
    q.rename(root / "taken" / q.name)
    assert resolve._resolver_live(root, foo, "foo") is True


@pytest.mark.parametrize("tests", ["/some/tests/path", {"repo": pathlib.Path("test_x.py")}, {"repo": "tests/test_x.py"}, {"repo": "test_x.py"}])
def test_plan_without_a_configured_test_command_does_not_raise(tmp_path, tests):
    root = _root(tmp_path)
    repo = _repo_with_branch(tmp_path)
    (root / "done" / "x.md").write_text(f"cwd: {repo}\nlane: any\ncampaign: c1\nDo x.\n")
    (root / "STATUS.tsv").write_text("2026-12-21T05:00Z\tdeepseek\tx\tok\tcommits=1 sha=x\t1s\t-\n")
    lines = []
    res = campaign.plan("c1", root=root, tests=tests, out=lines.append)
    assert res["merged"] == 1, lines
    assert isinstance(res["test"], str) and res["test"] == "pass", lines


def test_overlapping_write_sets_never_run_at_once(swarm_stack, tmp_path):
    st = swarm_stack({"one": lane(), "two": lane(gateway="other")}, repos={"parallel": True})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    repo = _repo_with_branch(tmp_path)
    for i, (tid, paths) in enumerate((("o1", "a.py"), ("o2", "a.py"), ("o3", "b.py"))):
        p = _brief(st.root, "queue", tid, f"cwd: {repo}\nlane: any\npaths: {paths}\nChange {tid} and test.\n")
        os.utime(p, (time.time() - 60 + i,) * 2)
    assert run.take("one")["id"] == "o1"
    run.running.clear(); run.pools.active.clear()
    assert run.take("two")["id"] == "o3", "o2 writes what o1 is writing"
    run.running.clear(); run.pools.active.clear()
    assert run.take("one") is None
    (st.root / "taken" / "o1.md").unlink()
    assert run.take("one")["id"] == "o2"


def test_settings_scan_reads_only_records_that_changed(tmp_path, monkeypatch):
    import json
    from swarm.core import campaign as core
    root = _root(tmp_path); out = root / "out"
    (out / "a.free.json").write_text(json.dumps({"job": "a", "campaign": "c1"}))
    (out / "b.free.json").write_text(json.dumps({"job": "b"}))
    assert core._settings_campaigns(root) == {"a": "c1"}
    reads, real = [], core.read
    monkeypatch.setattr(core, "read", lambda p: reads.append(pathlib.Path(p).name) or real(p))
    (out / "b.free.json").write_text(json.dumps({"job": "b", "campaign": "c22"}))
    assert core._settings_campaigns(root) == {"a": "c1", "b": "c22"} and reads == ["b.free.json"]
    (out / "a.free.json").unlink()
    assert core._settings_campaigns(root) == {"b": "c22"}
    out.chmod(0)   # an out/ that cannot be read answers nothing, it does not stop the caller
    try: assert core._settings_campaigns(root) == {}
    finally: out.chmod(0o755)
