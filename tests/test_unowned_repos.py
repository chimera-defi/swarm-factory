import datetime as dt
import json
import os
import sys
import time

import pytest

from conftest import commit, git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state
from swarm.core import queue
from swarm.core.landing import branch


def test_unowned_repos_get_no_sweeps():
    R = {"repos": {"public": ["a", "old"], "private": ["b"], "extra_private": ["/x/old2"], "unowned": ["old", "old2"]}}
    assert queue.sweep_repos(R) == ["a", "b"]


def test_the_train_neither_lists_nor_merges_an_unowned_repo(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()}, repos={"unowned": ["old"]})
    from swarm.core.landing import ready as land_ready
    from swarm.core.landing import train as M
    point_root(st.root, M)
    point_root(st.root, land_ready)
    old, kept = mkrepo(tmp_path / "old"), mkrepo(tmp_path / "kept")
    for repo, tid in ((old, "ua"), (kept, "ka")):
        make_branch(repo, tid, [("new.txt", "lane\n")])
        add_worktree(st.root, repo, tid)
        ready(st.root, tid)
    cfg = {"auto": [str(old), str(kept)], "tests": {"old": "true", "kept": "true"}}
    assert [r[1] for r in land_ready.rows(land_ready.listed_repos(cfg, st.root))] == ["lane/ka-swarm"]
    M.run_tick(root=st.root, cfg=cfg, now=time.time())
    assert (kept / "new.txt").exists() and not (old / "new.txt").exists()
    assert not train_state(st.root, "lane/ua-swarm")


def test_the_status_line_counts_owner_prs_as_the_landing_pass_does(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()}, repos={"unowned": ["old"]})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    row = lambda tid, repo: {"state": "tested", "repo": str(tmp_path / repo), "tid": tid}
    (st.root / "train.json").write_text(json.dumps({"branches": {f"lane/{t}-swarm": row(t, r) for t, r in (("a", "app"), ("b", "app"), ("c", "app"), ("d", "old"))}}))
    for t in "abcd": ready(st.root, t)
    line = lambda: branch.status_line(st.root, 0, {"auto": []})
    assert "awaiting owner PR 3)" in line()
    (st.root / "LAND_SHARE.md").write_text("# Landing\n\nTested owner-PR rows: owner needed 1, already merged 1, land_skip 1\n")
    assert "tested 1 " in line() and "awaiting owner PR 1), nothing to land 2" in line()
    old = time.time() - 3 * 3600
    os.utime(st.root / "LAND_SHARE.md", (old, old))
    assert "tested 3 " in line() and "awaiting owner PR 3), nothing to land 0" in line()


def test_done_but_not_landed_counts_only_open_builds_in_owned_repos(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()}, repos={"unowned": ["old"]})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "live"
    (root / "done").mkdir(parents=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    now = dt.datetime.now(dt.timezone.utc)
    app, old = mkrepo(tmp_path / "app"), mkrepo(tmp_path / "old")
    con = T.connect()
    for job, repo in (("open", app), ("shelved", app), ("res-open", app), ("land-app-1", app), ("stray", old)):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        sha = commit(repo, job, now.timestamp() - 8 * 3600)
        git(repo, "checkout", "-q", "main")
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\n")
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)",
                    (job, sha, pulse.iso_minute(now - dt.timedelta(hours=8))))
    con.commit(); con.close()
    git(app, "update-ref", "refs/archive/lane/shelved-swarm", "lane/shelved-swarm")
    git(app, "branch", "-q", "-D", "lane/shelved-swarm")
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0)


def test_fill_skips_unowned_repos(swarm_stack, tmp_path):
    import os
    import subprocess
    from conftest import REPO, lane
    st = swarm_stack({"any": lane()}, repos={"workspace": str(tmp_path) + "/", "public": ["repo", "old"],
                                             "private": [], "extra_private": [], "unowned": ["old"]})
    for name in ("repo", "old"):
        (tmp_path / name).mkdir()
    env = {**os.environ, "SWARM_COPY_ACTS": "1", "SWARM_ROOT": str(st.root),
           "SWARM_ROUTING": str(st.routing)}
    env.pop("SWARM_SWEEP_DUE", None)
    p = subprocess.run([sys.executable, str(REPO / "src/swarm/fill.py"), "r1", "hunt"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    queued = sorted(f.name for f in (st.root / "queue").glob("hunt-*.md"))
    assert len(queued) == 1 and queued[0].startswith("hunt-repo-"), queued


def test_reviews_on_unowned_repo_are_not_queued_or_started(swarm_stack, tmp_path, monkeypatch):
    from swarm.core import config
    st = swarm_stack({"any": lane()}, repos={"unowned": ["old"]})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    monkeypatch.setattr(config, "unowned", lambda: {"old"})
    r = mkrepo(tmp_path / "old")
    git(r, "checkout", "-q", "-b", "lane/x-swarm"); (r / "n.py").write_text("n = 1\n"); git(r, "add", "n.py"); git(r, "commit", "-qm", "n")
    (st.root / "STATUS.tsv").write_text("12:00Z\ta\tx\tok\tcommits=1\t2026-12-23T12:00Z\n")
    assert not run.queue_branch_review("x", str(r), "lane/x-swarm", str(r))
    assert not list((st.root / "queue").glob("*.md"))
    (st.root / "train.json").write_text(json.dumps({"branches": {"lane/x-swarm": {"state": "tested", "repo": str(r), "tid": "x"}}}))
    assert run.queue_tested_reviews() == 0
    f = st.root / "queue" / "rv-x.md"; f.write_text(f"cwd: {r}\nlane: any\nReview.\n")
    assert run.skip_reason("rv-x", str(r), f.read_text()) == "unowned repo"


def test_a_flat_guard_duty_patch_does_not_outlive_its_test():
    from swarm import ops_loop
    real = ops_loop.guard_duty
    fake = lambda st, duty, day=None: "patched"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ops_loop, "guard_duty", fake)
        assert ops_loop.guard_duty({}, lambda st: "") == "patched"
    assert ops_loop.guard_duty is real


def test_a_fresh_ops_loop_import_after_a_flat_patch_wires_the_owner_guard_duty():
    saved = sys.modules.pop("swarm.ops_loop", None)
    try:
        from swarm import ops_loop
        from swarm.addons import operator as op
        assert ops_loop._guard._orig is op.guard_duty
        assert ops_loop.guard_duty.__module__ == "swarm.ops_loop"
    finally:
        sys.modules.pop("swarm.ops_loop", None)
        if saved is not None:
            sys.modules["swarm.ops_loop"] = saved
