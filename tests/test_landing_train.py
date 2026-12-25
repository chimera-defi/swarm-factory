"""Merge train refusals that protect main, unsaved work, money and the train lock. Temp dirs only."""
import fcntl
import json
import threading
import time

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, res_briefs, train_state

LINES = "".join(f"l{i}\n" for i in range(20))


def _train(swarm_stack, tmp_path, files=()):
    st = swarm_stack({"plain": lane()})
    import merge_train as M
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    for name, text in files:
        (repo / name).write_text(text)
        git(repo, "add", name)
        git(repo, "commit", "-qm", name)
    return M, st.root, repo


def _branch(root, repo, tid, edits):
    make_branch(repo, tid, edits)
    add_worktree(root, repo, tid)
    ready(root, tid)


def _move_main(repo, name, text):
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-qm", "main moves")


def test_swarm_repo_work_files_stay_out_of_main_but_the_report_is_saved(swarm_stack):
    st = swarm_stack({"plain": lane()})
    import merge_train as M
    root = point_root(st.root, M)
    repo = root
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("/work/\n/out/\n/STATUS.tsv\n")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", ".gitignore", "a.txt")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-q", "-b", "lane/wp-swarm")
    (repo / "feature.txt").write_text("feature\n")
    (repo / "work" / "wp").mkdir(parents=True)
    (repo / "work" / "wp" / "report.md").write_text("the report\n")
    git(repo, "add", "feature.txt")
    git(repo, "add", "-f", "work/wp/report.md")
    git(repo, "commit", "-qm", "work wp")
    git(repo, "checkout", "-q", "main")
    add_worktree(root, repo, "wp")
    ready(root, "wp")

    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())

    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "feature.txt" in names and not any(p == "work" or p.startswith("work/") for p in names)
    assert (root / "out" / "work-reports" / "wp" / "work" / "wp" / "report.md").read_text() == "the report\n"


def test_work_files_in_other_repos_still_land_unchanged(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "ow", [("feature.txt", "feature\n"), ("work/ow/report.md", "other repo report\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "work" / "ow" / "report.md").read_text() == "other repo report\n"
    assert not (root / "out" / "work-reports" / "ow").exists()


def test_one_resolver_per_conflict(swarm_stack, tmp_path):
    """A resolve that ends without a branch parks: main moving elsewhere buys no second model job, a changed conflict does."""
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _branch(root, repo, "hh", [("c.txt", "theirs\n" + LINES[3:])])
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    cfg = land_cfg(repo)
    M.run_tick(root=root, cfg=cfg, now=time.time())
    assert res_briefs(root) == ["res-hh.md"]
    (root / "queue" / "res-hh.md").rename(root / "done" / "res-hh.md")
    M.run_tick(root=root, cfg=cfg, now=time.time() + 1)
    _move_main(repo, "other.txt", "x\n")
    M.run_tick(root=root, cfg=cfg, now=time.time() + 2)
    assert train_state(root, "lane/hh-swarm")["state"] == "parked" and not res_briefs(root)
    _move_main(repo, "c.txt", "yours\n" + LINES[3:])
    M.run_tick(root=root, cfg=cfg, now=time.time() + 3)
    assert res_briefs(root) == ["res-hh.md"]


def test_a_branch_that_guts_a_file_is_refused_as_stale(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("big.txt", LINES)])
    _branch(root, repo, "dd", [("big.txt", "keep\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/dd-swarm")["state"] == "stale-base"
    assert (repo / "big.txt").read_text() == LINES


def test_uncommitted_edits_in_the_main_checkout_are_not_merged_over(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _branch(root, repo, "cc", [("c.txt", LINES + "lane\n")])
    (repo / "c.txt").write_text("unsaved\n")
    before = git(repo, "rev-parse", "main")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/cc-swarm")["state"] == "dirty-overlap"
    assert (repo / "c.txt").read_text() == "unsaved\n" and git(repo, "rev-parse", "main") == before


def test_an_owners_merge_in_progress_in_the_main_checkout_is_not_aborted(swarm_stack, tmp_path):
    """Resolved and staged on main, not committed: git refuses the train's merge, and the train's `merge --abort` then threw the resolution away."""
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    git(repo, "checkout", "-q", "-b", "owner")
    _move_main(repo, "c.txt", "theirs\n" + LINES[3:])
    git(repo, "checkout", "-q", "main")
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    _branch(root, repo, "mp", [("new.txt", "lane\n")])
    git(repo, "merge", "owner", check=False)
    (repo / "c.txt").write_text("resolved by hand\n")
    git(repo, "add", "c.txt")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "c.txt").read_text() == "resolved by hand\n" and (repo / ".git" / "MERGE_HEAD").exists()
    assert train_state(root, "lane/mp-swarm")["state"] == "dirty-overlap"
    git(repo, "commit", "-qm", "owner merge")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    assert (repo / "new.txt").exists(), "lands once the owner has finished"


def _unmerged(repo, wt):
    git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _move_main(repo, "c.txt", "side\n")
    git(repo, "checkout", "-q", "main")
    git(wt, "cherry-pick", "-n", "side", check=False)   # unmerged paths with no merge or rebase to abort
    assert git(wt, "status", "--porcelain").startswith(("UU", "AA", "DU", "UD"))
    return "c.txt", "side"


def _branch_gone(repo, wt):
    git(wt, "checkout", "-q", "-b", "gone")
    git(repo, "update-ref", "-d", "refs/heads/gone")   # HEAD names a branch that is no more: every file is staged as new
    return "c.txt", "l0"


def _left_by_a_test(repo, wt):
    (wt / "c.txt").write_text("written by a test\n")
    return "c.txt", "written by a test"


def _untracked_in_the_way(repo, wt):
    (wt / "new.txt").write_text("generated\n")
    return "new.txt", "generated"


@pytest.mark.parametrize("spoil", [_unmerged, _branch_gone, _left_by_a_test, _untracked_in_the_way])
def test_a_dirty_train_worktree_is_saved_and_reset_not_refused_forever(swarm_stack, tmp_path, spoil):
    """12-22 to 12-24: four repos' train worktrees stayed dirty and every pass said "refused worktree dirty"; nothing cleaned them."""
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _move_main(repo, "c.txt", LINES + "more\n")
    wt = root / "work" / "train-repo"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    path, text = spoil(repo, wt)
    _branch(root, repo, "dw", [("new.txt", "lane\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/dw-swarm").get("state") == "merged"
    assert (repo / "new.txt").read_text() == "lane\n" and (repo / "c.txt").read_text() == LINES + "more\n"
    (pin,) = git(repo, "for-each-ref", "--format=%(refname)", "refs/swarm-pin/").split()
    assert text in git(repo, "show", f"{pin}:{path}"), "what was there is kept"


def test_a_train_dir_that_is_no_worktree_never_resets_the_checkout_around_it(swarm_stack, tmp_path):
    from swarm.core.landing import branch
    M, root, repo = _train(swarm_stack, tmp_path)
    (repo / "a.txt").write_text("unsaved\n")
    (repo / "work" / "train-repo").mkdir(parents=True)
    assert branch._worktree(repo, repo / "work" / "train-repo", "main")
    assert (repo / "a.txt").read_text() == "unsaved\n" and git(repo, "status", "--porcelain").startswith(" M a.txt")


def test_a_submodule_at_another_commit_does_not_block_the_train(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    lib = mkrepo(tmp_path / "lib")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "lib")
    git(repo, "commit", "-qm", "lib")
    wt = root / "work" / "train-repo"
    git(repo, "worktree", "add", "-q", "--detach", str(wt), "main")
    git(wt, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q")
    git(wt / "lib", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "other pin")
    _branch(root, repo, "sm", [("new.txt", "lane\n")])
    pin = git(repo, "rev-parse", "main:lib")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/sm-swarm").get("state") == "merged"
    assert git(repo, "rev-parse", "main:lib") == pin


def test_a_dropped_resolver_output_is_never_landed(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _branch(root, repo, "ro", [("c.txt", "theirs\n" + LINES[3:])])
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    git(repo, "branch", "lane/res-ro-swarm", "main")
    git(repo, "checkout", "-q", "lane/res-ro-swarm")
    _move_main(repo, "resolved.txt", "x\n")
    git(repo, "checkout", "-q", "main")
    (root / "queue" / "res-ro.md").rename(root / "done" / "res-ro.md")
    (root / "out" / "rv-ro.plain.log").unlink()
    git(repo, "worktree", "remove", "--force", str(root / "work" / "ro"))
    git(repo, "branch", "-D", "lane/ro-swarm")
    (root / "dropped.tsv").write_text("lane/ro-swarm\tsuperseded-by:other\tmanual\n")
    for i in range(1, 3):
        M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + i)
    assert not (repo / "resolved.txt").exists() and (repo / "c.txt").read_text().startswith("mine")


def test_a_drop_or_hold_made_while_the_train_tests_stops_the_merge(swarm_stack, tmp_path, monkeypatch):
    """12-24: a branch dropped two minutes before its merge landed anyway; the pass had read the drop list at its start."""
    from swarm.core.landing import train
    M, root, repo = _train(swarm_stack, tmp_path)
    before, hold = git(repo, "rev-parse", "main"), []

    def while_testing(act):
        monkeypatch.setattr(train, "_run_tests", lambda cmd, wt: (act(), (True, ""))[1])

    monkeypatch.setattr(train, "_ROUTING_LOAD", lambda: {"landing": {"hold": hold}})
    _branch(root, repo, "dr", [("dr.txt", "x\n")])
    while_testing(lambda: (root / "dropped.tsv").write_text("lane/dr-swarm\tvoid (hold)\t\n"))
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/dr-swarm")["state"] == "dropped" and git(repo, "rev-parse", "main") == before
    _branch(root, repo, "ho", [("ho.txt", "x\n")])
    while_testing(lambda: hold.append({"repo": str(repo), "owner": "o", "why": "w"}))
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    assert train_state(root, "lane/ho-swarm")["state"] == "tested" and git(repo, "rev-parse", "main") == before
    hold.clear()
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 2)
    assert (repo / "ho.txt").exists() and not (repo / "dr.txt").exists()


def test_a_review_commit_adding_a_file_the_build_did_not_touch_is_refused(swarm_stack, tmp_path):
    """PR-only repo: the reviewer's fix to a built file travels on the train branch; a stray .env stops it."""
    M, root, repo = _train(swarm_stack, tmp_path)
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git"))
    git(repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(repo, "push", "-q", "origin", "main")
    for tid, extra in (("ok", []), ("leak", [(".env", "X=1\n")])):
        make_branch(repo, tid, [(f"{tid}.txt", "feature\n")])
        git(repo, "branch", f"lane/rv-{tid}-swarm", f"lane/{tid}-swarm")
        git(repo, "checkout", "-q", f"lane/rv-{tid}-swarm")
        for name, text in [(f"{tid}.txt", "fixed\n"), *extra]:
            (repo / name).write_text(text)
            git(repo, "add", name)
        git(repo, "commit", "-qm", "review fix")
        git(repo, "checkout", "-q", "main")
        add_worktree(root, repo, tid)
        ready(root, tid)
    before = git(repo, "rev-parse", "main")
    M.run_tick(root=root, cfg={"auto": [], "pr_only": [str(repo)], "tests": {"repo": "true"}}, now=time.time())
    assert git(repo, "rev-parse", "main") == before
    assert git(repo, "show", "lane/ok-train:ok.txt") == "fixed\n"
    assert train_state(root, "lane/leak-swarm")["state"] == "rv-conflict"
    refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/lane/leak-train").split()
    assert not any(".env" in git(repo, "ls-tree", "--name-only", ref) for ref in refs)


def test_a_hung_box_test_frees_the_train_lock(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "hz", [("h.txt", "x\n")])
    hang, gone = threading.Event(), []
    monkeypatch.setattr(M, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(M.sandbox, "run_job", lambda *a, **k: (hang.wait(10), (0, "late", b"", b""))[1])
    monkeypatch.setattr(M, "SANDBOX_TEST_LIMIT", 0.1)
    monkeypatch.setattr(M.sandbox_a37, "create", lambda job: "box")
    monkeypatch.setattr(M.sandbox_a37, "release", lambda did: None)
    monkeypatch.setattr(M.sandbox_a37, "delete", gone.append)
    try:
        M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    finally:
        hang.set()
    assert train_state(root, "lane/hz-swarm")["state"] == "test-timeout" and gone == ["box"]
    with open(root / ".train.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_swarm_land_lands_only_through_the_train(swarm_stack, tmp_path):
    """The manual command cannot merge a red or unreviewed branch."""
    import os, subprocess, sys
    from conftest import REPO
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(root, repo, "x")

    def land(test):
        return subprocess.run([sys.executable, str(REPO / "swarm-land"), str(repo), "lane/x-swarm",
                               "--test", test, "--root", str(root)], capture_output=True, text=True, env=dict(os.environ))

    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))
    assert land("true").returncode != 0 and not (repo / "b.txt").exists(), "unreviewed"
    ready(root, "x")
    assert land("false").returncode != 0 and not (repo / "b.txt").exists(), "red test"
    ok = land("true")
    assert ok.returncode == 0 and (repo / "b.txt").exists(), ok.stdout + ok.stderr


def test_swarm_land_waits_when_the_train_is_busy(swarm_stack, tmp_path):
    import os, subprocess, sys
    from conftest import REPO
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "w", [("b.txt", "feature\n")])
    add_worktree(root, repo, "w")
    ready(root, "w")
    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))
    lock = open(root / ".train.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    timer = threading.Timer(0.4, lock.close)
    timer.start()
    try:
        r = subprocess.run([sys.executable, str(REPO / "swarm-land"), str(repo), "lane/w-swarm", "--test", "true", "--root", str(root)],
                           capture_output=True, text=True, env=dict(os.environ))
    finally:
        timer.cancel(); lock.close()
    assert r.returncode == 0 and (repo / "b.txt").exists(), r.stdout + r.stderr


def test_one_resolver_per_repo_at_a_time(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    for tid in ("aa", "bb"):
        _branch(root, repo, tid, [("c.txt", f"{tid}\n" + LINES[3:])])
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert len(res_briefs(root)) == 1
    assert sorted(train_state(root, f"lane/{t}-swarm")["state"] for t in ("aa", "bb")) == ["resolving", "waiting-resolver"]


def test_a_queued_resolver_does_not_stall_clean_work_and_a_batched_one_waits_for_its_carrier(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "ww", [("w.txt", "clean\n")])
    (root / "queue" / "res-other.md").write_text(f"cwd: {root}/work/train-repo\nlane: any\nresolve\n")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "w.txt").exists()
    (root / "queue-merged").mkdir()
    (root / "queue-merged" / "rb-repo-bar.md").write_text("old\n")
    (root / "queue-merged" / "INDEX.tsv").write_text("rbb-1\trb-repo-bar\t2026-01-01T00:00Z\tgroom\n")
    (root / "queue" / "rbb-1.md").write_text("carrier\n")
    assert not M._brief_done(root, "rb-repo-bar")
    (root / "queue" / "rbb-1.md").rename(root / "done" / "rbb-1.md")
    assert M._brief_done(root, "rb-repo-bar")


def test_root_REPORT_md_is_never_merged(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("REPORT.md", "main report\n")])
    _branch(root, repo, "rp", [("REPORT.md", "job report\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/rp-swarm")["state"] == "report-only"
    assert (repo / "REPORT.md").read_text() == "main report\n"
