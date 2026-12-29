"""Restack: default-branch choice, branch/tid naming, brief-family matching, the running guard,
LAND_READY eligibility, clean/conflict/dirty rebase outcomes and the injected flat dependencies."""
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core.landing import restack, state as landing_state

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=ENV).stdout.strip()


def mkrepo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def lane(repo, name, path, text, base="main"):
    git(repo, "checkout", "-q", "-b", f"lane/{name}-swarm", base)
    (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_naming_helpers():
    assert restack.tid("lane/foo-swarm") == "foo"
    assert restack.family("lane/foo-cont-swarm") == "foo"
    assert restack.family("lane/foo-retry-rq-swarm") == "foo"
    assert restack._brief_base("rb-repo-foo-cont") == "rb-repo-foo"
    assert restack.OPEN.match("lane/foo-swarm")
    for excluded in ("lane/rv-foo-swarm", "lane/rv2-foo-swarm", "lane/rb-foo-swarm",
                     "lane/rbb-foo-swarm", "lane/res-foo-swarm", "lane/resb-foo-swarm",
                     "lane/train-foo-swarm", "lane/land-foo-swarm"):
        assert not restack.OPEN.match(excluded), excluded


def test_brief_for_branch_matches_family():
    assert restack._brief_for_branch("foo", "see lane/foo-swarm here", "lane/foo-swarm", "foo", "foo")
    assert restack._brief_for_branch("foo-cont", "", "lane/foo-swarm", "foo", "foo")
    assert restack._brief_for_branch("rb-repo-foo", "", "lane/foo-swarm", "foo", "foo")
    assert not restack._brief_for_branch("other", "unrelated", "lane/foo-swarm", "foo", "foo")


def test_default_branch_prefers_local_tip(tmp_path):
    repo = mkrepo(tmp_path)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert restack.default_branch(repo) == "main"
    assert restack.default_branch(repo, pr_only=True) == "origin/main"


def test_ahead_counts_excludes_commits_on_origin_when_main_lags(tmp_path):
    from swarm.addons import rework
    from swarm.core import history

    repo = mkrepo(tmp_path)
    landed = lane(repo, "landed", "b.txt", "merged")
    git(repo, "update-ref", "refs/remotes/origin/main", landed)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    lane(repo, "open", "c.txt", "pending", base="origin/main")
    assert rework._repo_main(repo, {}) == "origin/main"
    assert history.verify_landed_sha(repo, landed)[0] == landed
    assert history.ahead_counts(repo, ["lane/landed-swarm", "lane/open-swarm"]) == {"lane/open-swarm": 1}


def test_running_guard_reads_taken(tmp_path):
    root = tmp_path / "root"
    (root / "taken").mkdir(parents=True)
    (root / "taken" / "rb-repo-foo.md").write_text(
        "cwd: x\nlane: any\nresolve conflicts of lane/foo-swarm onto main\n")
    assert restack.running(root, "lane/foo-swarm")
    assert not restack.running(root, "lane/bar-swarm")


def test_ready_branches(tmp_path):
    repo = mkrepo(tmp_path)
    (tmp_path / "LAND_READY.tsv").write_text("repo\tlane/foo-swarm\t1\tland\tnone\tREADY\t\n")
    assert landing_state.ready_branches(tmp_path, repo) == {"lane/foo-swarm"}


def test_rebase_branch_clean_conflict_noop(tmp_path):
    repo = mkrepo(tmp_path)
    clean = lane(repo, "clean", "b.txt", "clean\n")
    conflict = lane(repo, "conflict", "a.txt", "lane side\n")
    (repo / "a.txt").write_text("main side\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves and conflicts")
    main = git(repo, "rev-parse", "main")

    assert restack.rebase_branch(repo, "lane/clean-swarm", main) == ("clean", clean)
    assert git(repo, "rev-list", "--count", "lane/clean-swarm..main") == "0"
    assert git(repo, "rev-parse", "refs/swarm-rebased/clean") == clean

    assert restack.rebase_branch(repo, "lane/conflict-swarm", main) == ("conflict", conflict)
    assert git(repo, "rev-parse", "lane/conflict-swarm") == conflict

    assert restack.rebase_branch(repo, "lane/clean-swarm", main)[0] == "noop"


def test_rebase_branch_dirty(tmp_path):
    repo = mkrepo(tmp_path)
    lane(repo, "dirty", "d.txt", "d\n")
    (repo / "m.txt").write_text("main\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    main = git(repo, "rev-parse", "main")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "lane/dirty-swarm")
    (wt / "wip.txt").write_text("uncommitted\n")
    assert restack.worktree_of(repo, "lane/dirty-swarm")[1] is True
    assert restack.rebase_branch(repo, "lane/dirty-swarm", main)[0] == "dirty"


def test_tick_only_restacks_ready_or_live(tmp_path):
    repo = mkrepo(tmp_path)
    lane(repo, "ready", "r.txt", "r\n")
    lane(repo, "live", "l.txt", "l\n")
    unlisted = lane(repo, "unlisted", "u.txt", "u\n")
    (repo / "m.txt").write_text("m\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    root = tmp_path / "root"
    (root / "queue").mkdir(parents=True)
    (root / "taken").mkdir()
    (root / "LAND_READY.tsv").write_text("repo\tlane/ready-swarm\t1\tland\tnone\tREADY\t\n")
    (root / "queue" / "live-cont.md").write_text(f"cwd: {repo}\nlane: any\ncontinue live\n")

    line = restack.tick(root=root, cfg={"auto": [str(repo)]})
    assert "2 rebased" in line and "0 conflicts" in line, line
    assert git(repo, "rev-list", "--count", "lane/ready-swarm..main") == "0"
    assert git(repo, "rev-list", "--count", "lane/live-swarm..main") == "0"
    assert git(repo, "rev-parse", "lane/unlisted-swarm") == unlisted


def test_auto_and_landing_repos(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    cfg = {"auto": [str(a), str(b)], "pr_only": [str(b)]}
    assert restack.auto_repos(cfg, tmp_path) == [str(a.resolve())]
    assert restack.landing_repos(cfg, tmp_path) == sorted({str(a.resolve()), str(b.resolve())})


def _moved_main(repo):
    (repo / "m.txt").write_text("main\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "main moves")
    return git(repo, "rev-parse", "main")


def test_resolution_branch_accepts_a_commit_on_top_of_main_not_an_ancestor_of_it(tmp_path):
    repo = mkrepo(tmp_path)
    old = git(repo, "rev-parse", "main")
    main = _moved_main(repo)
    git(repo, "branch", "lane/rb-x-swarm", old)
    git(repo, "checkout", "-q", "-b", "lane/res-x-swarm", main)
    (repo / "r.txt").write_text("r\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "resolution")
    git(repo, "checkout", "-q", "main")
    branches = {"lane/x-swarm": "", "lane/rb-x-swarm": "", "lane/res-x-swarm": ""}
    assert restack._resolution_branch(repo, "lane/x-swarm", main, tmp_path, branches) == "lane/res-x-swarm"
    del branches["lane/res-x-swarm"]
    assert restack._resolution_branch(repo, "lane/x-swarm", main, tmp_path, branches) is None


def test_tick_never_moves_a_branch_held_by_a_review_or_resolver_job(tmp_path):
    repo = mkrepo(tmp_path)
    shas = {n: lane(repo, n, f"{n}.txt", n) for n in ("revd", "solved")}
    lane(repo, "adopt", "x.txt", "x")
    git(repo, "branch", "lane/adopt-rs", _moved_main(repo))
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "rv2-revd.md").write_text("cwd: x\nlane: any\nreview\n")
    (tmp_path / "taken" / "res-solved.md").write_text("cwd: x\nlane: any\nResolve lane/solved-swarm onto main\n")
    (tmp_path / "LAND_READY.tsv").write_text("".join(f"repo\tlane/{n}-swarm\t1\tnone\tnone\tREADY\n" for n in (*shas, "adopt")))
    restack.tick(root=tmp_path, cfg={"auto": [str(repo)]})
    for n, sha in shas.items():
        assert git(repo, "rev-parse", f"lane/{n}-swarm") == sha, n
    # an -rs branch that is only main must not replace the lane's own work
    assert git(repo, "show", "lane/adopt-swarm:x.txt") == "x"


def test_no_move_without_a_saved_old_tip(tmp_path):
    repo = mkrepo(tmp_path)
    old = lane(repo, "snack", "s.txt", "s")
    main = _moved_main(repo)
    git(repo, "update-ref", "refs/swarm-rebased/snack/blocker", main)
    restack.rebase_branch(repo, "lane/snack-swarm", main)
    assert git(repo, "rev-parse", "lane/snack-swarm") == old


@pytest.mark.parametrize("adopt", [False, True])
def test_a_commit_put_on_the_branch_meanwhile_is_not_lost(tmp_path, monkeypatch, adopt):
    """Another process moves only the ref (a push, a second rebase) after the old tip was read."""
    repo = mkrepo(tmp_path)
    lane(repo, "x", "x.txt", "x\n")
    branches = {"lane/x-swarm": ""}
    if adopt:
        branches["lane/x-rs"] = lane(repo, "fix", "fix.txt", "fix\n")
        git(repo, "branch", "-m", "lane/fix-swarm", "lane/x-rs")
    main, real, late = _moved_main(repo), restack._g, []

    def racing(d, *a, timeout=600):
        got = real(d, *a, timeout=timeout)
        if a[:2] == ("update-ref", "refs/swarm-rebased/x") and not late:
            tip = git(repo, "rev-parse", "lane/x-swarm")
            late.append(git(repo, "commit-tree", tip + "^{tree}", "-p", tip, "-m", "late"))
            git(repo, "update-ref", "refs/heads/lane/x-swarm", late[0], tip)
        return got

    monkeypatch.setattr(restack, "_g", racing)
    if adopt: assert restack._adopt_resolution(repo, "lane/x-swarm", main, tmp_path, branches) is False
    else: assert restack.rebase_branch(repo, "lane/x-swarm", main)[0] == "skip"
    assert git(repo, "rev-parse", "lane/x-swarm") == late[0]


@pytest.mark.parametrize("broken,state", [(("status", "--porcelain"), "dirty"), (("rebase", "--abort"), "conflict")])
def test_a_failing_git_command_leaves_the_worktree_as_it_was(tmp_path, monkeypatch, broken, state):
    repo = mkrepo(tmp_path)
    old = lane(repo, "wt", "a.txt", "lane\n")
    (repo / "a.txt").write_text("main\n")
    git(repo, "commit", "-qam", "conflict")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "lane/wt-swarm")
    real = restack._g

    def fake(d, *a, timeout=600):
        return (1, "simulated") if str(d) == str(wt) and a[:2] == broken else real(d, *a, timeout=timeout)

    monkeypatch.setattr(restack, "_g", fake)
    assert restack.rebase_branch(repo, "lane/wt-swarm", git(repo, "rev-parse", "main"))[0] == state
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "lane/wt-swarm"
    assert git(wt, "rev-parse", "HEAD") == old and git(wt, "status", "--porcelain") == ""


def test_tick_skips_a_repo_or_branch_under_an_active_hold(tmp_path, monkeypatch):
    monkeypatch.setattr(restack.config, "load", lambda: {"repos": {"workspace": str(tmp_path)}})
    repo = mkrepo(tmp_path, "held-repo")
    other = mkrepo(tmp_path, "held-branch")
    shas = {n: lane(repo, n, f"{n}.txt", n) for n in ("whole",)}
    bsha = lane(other, "part", "p.txt", "p\n")
    osha = lane(other, "free", "f.txt", "f\n")
    for r in (repo, other):
        (r / "m.txt").write_text("m\n")
        git(r, "add", "-A")
        git(r, "commit", "-qm", "main moves")
    (tmp_path / "LAND_READY.tsv").write_text(
        "held-repo\tlane/whole-swarm\t1\tland\tnone\tREADY\n"
        "held-branch\tlane/part-swarm\t1\tland\tnone\tREADY\n"
        "held-branch\tlane/free-swarm\t1\tland\tnone\tREADY\n")
    cfg = {"auto": [str(repo), str(other)],
           "hold": [{"repo": str(repo), "owner": "o", "why": "landing"},
                    {"repo": other.name, "branch": "lane/part-swarm", "owner": "o", "why": "landing"}]}
    line = restack.tick(root=tmp_path, cfg=cfg)
    assert "2 held" in line, line
    assert git(repo, "rev-parse", "lane/whole-swarm") == shas["whole"]
    assert git(other, "rev-parse", "lane/part-swarm") == bsha
    assert git(other, "rev-list", "--count", "lane/free-swarm..main") == "0"
    assert osha != git(other, "rev-parse", "lane/free-swarm")


def test_tick_keeps_a_branch_on_unpushed_local_main_when_origin_lags(tmp_path):
    repo = mkrepo(tmp_path)
    base = git(repo, "rev-parse", "main")
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    (repo / "landed.txt").write_text("already on local main\n")
    git(repo, "add", "-A"); git(repo, "commit", "-qm", "landed on local main, not pushed")
    sha = lane(repo, "built", "b.txt", "b\n", base="main")
    root = tmp_path / "root"; (root / "queue").mkdir(parents=True); (root / "taken").mkdir()
    (root / "LAND_READY.tsv").write_text("repo\tlane/built-swarm\t1\tland\tnone\tREADY\t\n")
    line = restack.tick(root=root, cfg={"auto": [str(repo)], "pr_only": [str(repo)]})
    assert "1 kept on an unpushed base" in line, line
    assert git(repo, "rev-parse", "lane/built-swarm") == sha, "the branch is not rewound onto the older origin/main"
