import datetime as dt
import json
import time

from conftest import commit, git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state
from swarm.core import queue


def test_unowned_repos_get_no_sweeps():
    R = {"repos": {"public": ["a", "old"], "private": ["b"], "extra_private": ["/x/old2"], "unowned": ["old", "old2"]}}
    assert queue.sweep_repos(R) == ["a", "b"]


def test_the_train_neither_lists_nor_merges_an_unowned_repo(swarm_stack, tmp_path):
    st = swarm_stack({"plain": lane()}, repos={"unowned": ["old"]})
    import land_ready
    import merge_train as M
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
    import merge_train as M
    point_root(st.root, M)
    row = lambda tid, repo: {"state": "tested", "repo": str(tmp_path / repo), "tid": tid}
    (st.root / "train.json").write_text(json.dumps({"branches": {f"lane/{t}-swarm": row(t, r) for t, r in (("a", "app"), ("b", "app"), ("c", "app"), ("d", "old"))}}))
    for t in "abcd": ready(st.root, t)
    line = lambda: M.status_line(st.root, 0, {"auto": []})
    assert "awaiting owner PR 3)" in line()
    (st.root / "LAND_SHARE.md").write_text("# Landing\n\nTested owner-PR rows: owner needed 1, already merged 1, land_skip 1\n")
    assert "tested 1 " in line() and "awaiting owner PR 1), nothing to land 2" in line()


def test_done_but_not_landed_counts_only_open_builds_in_owned_repos(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()}, repos={"unowned": ["old"]})
    import ops_loop  # noqa: F401  (wires the report add-ons)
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
