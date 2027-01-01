"""Rejected work must never land again: PR closed unmerged, reverted merge, rejected drop, or the same content renamed."""
import json
import os

from conftest import git, mkrepo, point_root
from fixtures_land import add_worktree, make_branch, ready, swarm_land


def _cfg_land(st, repo, root):
    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {pathlib_repo(repo): "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))


def pathlib_repo(repo):
    import pathlib
    return pathlib.Path(repo).name


def test_drop_rejected_stops_the_lander(swarm_stack, tmp_path, monkeypatch):
    import pathlib
    from conftest import point_root
    from swarm.core.landing import train as M
    from conftest import lane
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    ready(st.root, "x")
    (st.root / "dropped.tsv").write_text("lane/x-swarm\trejected:bloat\t\n")
    ok = swarm_land(repo, "lane/x-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_pr_closed_unmerged_stops_the_lander(swarm_stack, tmp_path, monkeypatch):
    import pathlib
    from conftest import point_root
    from swarm.core.landing import train as M
    import swarm.core.landing.reject as R
    from conftest import lane
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    ready(st.root, "x")
    monkeypatch.setattr(R, "pr_state", lambda repo, branch: "CLOSED")
    ok = swarm_land(repo, "lane/x-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_reverted_merge_stops_the_lander(swarm_stack, tmp_path, monkeypatch):
    import pathlib
    from conftest import point_root, commit
    from swarm.core.landing import train as M
    from conftest import lane
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    git(repo, "checkout", "-q", "-b", "lane/x-swarm")
    (repo / "b.txt").write_text("feature\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feature")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge x", "lane/x-swarm")
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD")
    ok = swarm_land(repo, "lane/x-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_renamed_copy_of_dropped_rejected_work_stops(swarm_stack, tmp_path):
    import pathlib
    from conftest import point_root
    from swarm.core.landing import train as M
    from conftest import lane
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    make_branch(repo, "y", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    add_worktree(st.root, repo, "y")
    ready(st.root, "x"); ready(st.root, "y")
    (st.root / "dropped.tsv").write_text("lane/x-swarm\trejected:off-brief\t\n")
    ok = swarm_land(repo, "lane/y-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_rejection_facts_are_not_reread_when_inputs_stand(tmp_path, monkeypatch):
    import swarm.core.landing.reject as R

    repo = mkrepo(tmp_path / "repo")
    root = tmp_path / "root"
    root.mkdir()
    make_branch(repo, "x", [("x.txt", "x\n")])
    real, calls = R.Rejections, []

    def counting(*args):
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(R, "Rejections", counting)
    R._CACHE.clear()
    R.rejected(root, str(repo), "lane/x-swarm")
    R.rejected(root, str(repo), "lane/x-swarm")
    assert len(calls) == 1
    git(repo, "branch", "lane/new-swarm", "lane/x-swarm")
    R.rejected(root, str(repo), "lane/x-swarm")
    assert len(calls) == 2


def test_rejected_drop_content_ids_are_read_side_by_side(tmp_path, monkeypatch):
    import threading
    import time
    import swarm.core.landing.reject as R

    repo = mkrepo(tmp_path / "repo")
    root = tmp_path / "root"
    root.mkdir()
    names = []
    for tid in ("x0", "x1", "x2", "x3"):
        names.append(make_branch(repo, tid, [(f"{tid}.txt", tid + "\n")]))
    (root / "dropped.tsv").write_text("".join(f"{b}\trejected:off-brief\t\n" for b in names))
    lock, active, peak = threading.Lock(), [0], [0]

    def fake_branch_ids(repo_, main, tip):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return frozenset()

    monkeypatch.setattr(R, "branch_ids", fake_branch_ids)
    R.Rejections(root, str(repo), "main")
    assert peak[0] >= 2


def test_requeued_rejected_work_may_land(swarm_stack, tmp_path):
    import pathlib
    from conftest import point_root
    from swarm.core.landing import train as M
    from conftest import lane
    import swarm.core.landing.reject as R
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    ready(st.root, "x")
    (st.root / "dropped.tsv").write_text("lane/x-swarm\trejected:bloat\t\n")
    (st.root / "queue" / "x-cont.md").write_text("cwd: %s\nlane: any\nredo\n" % repo)
    bad, why = R.rejected(st.root, repo, "lane/x-swarm")
    assert not bad, why


def test_renamed_copy_after_pr_closed_unmerged_stops(swarm_stack, tmp_path, monkeypatch):
    import pathlib
    from conftest import point_root
    from swarm.core.landing import train as M
    from conftest import lane
    import swarm.core.landing.reject as R
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    make_branch(repo, "y", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x"); add_worktree(st.root, repo, "y")
    ready(st.root, "x"); ready(st.root, "y")
    monkeypatch.setattr(R, "pr_state", lambda repo, branch: "")
    monkeypatch.setattr(R, "closed_heads", lambda root, repo, url: {"lane/x-swarm"})
    ok = swarm_land(repo, "lane/y-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_renamed_copy_after_reverted_merge_stops(swarm_stack, tmp_path):
    import pathlib
    from conftest import point_root, git as g
    from swarm.core.landing import train as M
    from conftest import lane
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    g(repo, "checkout", "-q", "main")
    g(repo, "merge", "--no-ff", "-q", "-m", "merge x", "lane/x-swarm")
    g(repo, "revert", "--no-edit", "-m", "1", "HEAD")
    make_branch(repo, "y", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "y")
    ready(st.root, "y")
    ok = swarm_land(repo, "lane/y-swarm", "true", st.root)
    assert ok.returncode != 0 and "is rejected work" in ok.stderr + ok.stdout, ok.stderr + ok.stdout


def test_a_pass_asks_github_once_per_repo(tmp_path, monkeypatch):
    """One call per local branch, asked again every 10 s, used the hourly GitHub quota and hung the tick (26 Dec)."""
    import swarm.core.landing.reject as R
    repo = mkrepo(tmp_path / "repo"); root = tmp_path / "root"; root.mkdir()
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    for i in range(6): make_branch(repo, f"b{i}", [(f"f{i}.txt", f"{i}\n")])
    make_branch(repo, "copy", [("f0.txt", "0\n")])
    pr = lambda n, b, s, x=False: {"number": n, "headRefName": f"lane/{b}-swarm", "state": s, "isCrossRepository": x}
    prs = [pr(9, "b1", "MERGED"), pr(8, "b2", "CLOSED"), pr(7, "b2", "OPEN"), pr(6, "b3", "CLOSED", True), pr(5, "b0", "CLOSED"), pr(4, "b1", "CLOSED")]
    calls, answer = [], [(0, json.dumps(prs))]
    monkeypatch.setattr(R, "gh_run", lambda repo, *a, **k: calls.append(a) or answer[0])
    bad = lambda: {b for b in ("b0", "b1", "b2", "b3", "b4", "b5", "copy") if R.rejected(root, repo, f"lane/{b}-swarm")[0]}
    assert bad() == {"b0", "copy"}, "closed, and its renamed copy; a reopened, merged or fork PR is not"
    R._CACHE.clear(); assert bad() == {"b0", "copy"} and len(calls) == 1, "another process reads the saved list"
    with monkeypatch.context() as m:
        m.setattr(R, "pr_state", lambda repo, branch: "OPEN")
        assert not R.rejected(root, repo, "lane/b0-swarm", ask=True)[0], "reopened since the list was read: the merge asks and goes on"
    monkeypatch.setattr(R, "CLOSED_S", -1); answer[0] = (1, ""); R._CACHE.clear()
    assert bad() == {"b0", "copy"} and len(calls) == 2, "gh failing keeps the last list"


def test_two_commit_branch_still_matches_rejected_commit(tmp_path):
    import swarm.core.landing.reject as R
    from conftest import commit as c
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "main").strip()
    make_branch(repo, "x", [("b.txt", "feature\n")])
    xtip = git(repo, "rev-parse", "lane/x-swarm").strip()
    git(repo, "checkout", "-q", "-b", "lane/y-swarm", "main")
    (repo / "b.txt").write_text("feature\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "copy of x")
    (repo / "c.txt").write_text("more\n")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-qm", "second commit")
    ytip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    assert R.log_ids(repo, base, ytip) & R.log_ids(repo, base, xtip), "per-commit patch ids must match despite a second commit"
    assert R.branch_ids(repo, "main", ytip) & R.branch_ids(repo, "main", xtip)


def test_closed_pr_cache_strips_remote_credentials(tmp_path, monkeypatch):
    import swarm.core.landing.reject as R
    repo = mkrepo(tmp_path / "repo"); root = tmp_path / "root"; root.mkdir()
    make_branch(repo, "x", [("b.txt", "feature\n")])
    prs = [{"number": 1, "headRefName": "lane/x-swarm", "state": "CLOSED", "isCrossRepository": False}]
    monkeypatch.setattr(R, "gh_run", lambda repo, *a, **k: (0, json.dumps(prs)))
    url = "https://user:secret-token@example.com/o/r.git"
    assert R.closed_heads(root, repo, url) == {"lane/x-swarm"}
    cached = "".join(p.read_text() for p in (root / "pr_closed").glob("*.json"))
    assert "secret-token" not in cached and "user@" not in cached
    assert json.loads(cached)["url"] == "https://example.com/o/r.git"


def test_a_train_pass_asks_github_only_for_the_branch_it_merges(swarm_stack, tmp_path, monkeypatch):
    """A red branch that never reaches merge must not spend a GitHub call on every pass or timer tick."""
    import time
    from conftest import lane, point_root
    from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state
    from swarm.core.landing import train as M
    import swarm.core.landing.reject as R
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "remote", "add", "origin", "https://github.com/example/r.git")
    make_branch(repo, "b0", [("ok.txt", "ok\n")])
    make_branch(repo, "bad", [("bad.txt", "bad\n")])
    add_worktree(st.root, repo, "b0")
    add_worktree(st.root, repo, "bad")
    ready(st.root, "b0"); ready(st.root, "bad")
    monkeypatch.setattr(R, "closed_heads", lambda root, repo, url: set())
    asked = []
    monkeypatch.setattr(R, "pr_state", lambda repo, branch: asked.append(branch) or "")
    out = M.run_tick(root=st.root, cfg=land_cfg(repo, "test ! -f bad.txt"), now=time.time())
    assert "lane/b0-swarm: merged " in out and "lane/bad-swarm: blocked test" in out, out
    assert asked == ["lane/b0-swarm"], asked
    assert train_state(st.root, "lane/b0-swarm")["state"] == "merged"
    assert not (repo / "bad.txt").exists(), "a red branch must not merge"
