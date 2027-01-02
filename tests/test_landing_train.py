"""Merge train refusals that protect main, unsaved work, money and the train lock. Temp dirs only."""
import fcntl
import json
import os
import pathlib
import threading
import time
import types

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, res_briefs, swarm_land, train_state
from swarm.boxes import agent37, job as sandbox
from swarm.core import notify, settings
from swarm.core.landing import branch, testrun

@pytest.fixture(autouse=True)
def _requirements_file(monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "landing.requirements_file", ("REQUIREMENTS.md", ""))


LINES = "".join(f"l{i}\n" for i in range(20))


def _train(swarm_stack, tmp_path, files=(), routing=None):
    st = swarm_stack({"plain": lane()}, **(routing or {}))
    from swarm.core.landing import train as M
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
    from swarm.core.landing import train as M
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


def test_a_swarm_repo_branch_that_only_touches_work_files_is_report_only(swarm_stack):
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    root = point_root(st.root, M)
    repo = root
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("/work/\n/out/\n/STATUS.tsv\n")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", ".gitignore", "a.txt")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-q", "-b", "lane/wp-swarm")
    (repo / "work" / "landprep-swarm-12270203").mkdir(parents=True)
    (repo / "work" / "landprep-swarm-12270203" / "LANDPREP_REPORT.md").write_text("the report\n")
    git(repo, "add", "-f", "work/landprep-swarm-12270203/LANDPREP_REPORT.md")
    git(repo, "commit", "-qm", "landprep work report")
    git(repo, "checkout", "-q", "main")
    add_worktree(root, repo, "wp")
    ready(root, "wp")
    assert M._report_only_branch(str(repo), "lane/wp-swarm", "main"), "work/ is live state in the swarm repo"
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/wp-swarm").get("state") == "report-only"
    assert "work" not in git(repo, "ls-tree", "--name-only", "main").splitlines()

def test_every_eligible_branch_is_reported_even_when_unserved(swarm_stack, tmp_path):
    """A pass limited to one merge still names the branch it could not reach and why."""
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "aa", [("a.txt", "a\n")])
    _branch(root, repo, "bb", [("b.txt", "b\n")])
    out = M.run_tick(root=root, cfg={**land_cfg(repo), "per_tick": 1}, now=time.time())
    assert ": merged " in out, out
    assert "lane/aa-swarm" in out and "lane/bb-swarm" in out, out
    merged = "lane/aa-swarm" if "lane/aa-swarm: merged" in out else "lane/bb-swarm"
    other = "lane/bb-swarm" if merged == "lane/aa-swarm" else "lane/aa-swarm"
    assert f"{other}: waiting (per-tick limit" in out, out
    assert (root / "LANDING.md").read_text().count(other) >= 1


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


def test_an_already_landed_branch_clears_a_stuck_resolving_row(monkeypatch, tmp_path):
    """A train row left 'resolving' for a branch that already landed must not keep holding it."""
    from swarm.core.landing import train as T
    branch = "lane/fx-meters-1226-swarm"
    obj = types.SimpleNamespace(root=tmp_path, st={"branches": {branch: {"state": "resolving"}}}, reported=set(), results=[])
    obj.say = types.MethodType(T.Pass.say, obj)
    monkeypatch.setattr(T, "_landed_skip", lambda *a: True)
    monkeypatch.setattr(T, "proof", types.SimpleNamespace(landed_set=lambda root: {branch}, log_no_landed=lambda *a: None))
    monkeypatch.setattr(T, "_proof", lambda *a: (True, "merge-parent"))
    run = types.SimpleNamespace(repo="r", name="n", base_ref="main")
    T.Pass.branch(obj, run, (branch, "fx-meters-1226", None, True))
    assert obj.st["branches"][branch]["state"] == ""
    assert obj.results == [f"n {branch}: already landed"]


def test_a_branch_that_guts_a_file_is_refused_as_stale(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("big.txt", LINES)])
    _branch(root, repo, "dd", [("big.txt", "keep\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/dd-swarm")["state"] == "stale-base"
    assert (repo / "big.txt").read_text() == LINES


def test_a_small_fix_to_a_small_file_is_not_stale(swarm_stack, tmp_path):
    """Three lines gone from a seven line file is a fix; a rebase cannot change that share, so refusing it never ends."""
    M, root, repo = _train(swarm_stack, tmp_path, [("small.py", "".join(f"a{i} = {i}\n" for i in range(7)))])
    _branch(root, repo, "sm", [("small.py", "".join(f"a{i} = {i}\n" for i in range(4)))])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/sm-swarm")["state"] == "merged"


def _req_cfg(repo): return land_cfg(repo) | {"requirements_file": "REQUIREMENTS.md"}


def test_a_requirements_file_is_only_a_rule_where_it_is_configured(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("REQUIREMENTS.md", "| feature | state |\n")])
    _branch(root, repo, "rq", [("feature.txt", "feature\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/rq-swarm")["state"] == "merged"


def test_a_branch_that_leaves_REQUIREMENTS_md_stale_still_lands_with_a_note(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("REQUIREMENTS.md", "| feature | state |\n")])
    _branch(root, repo, "rq", [("feature.txt", "feature\n")])
    M.run_tick(root=root, cfg=_req_cfg(repo), now=time.time())
    st = train_state(root, "lane/rq-swarm")
    assert st["state"] == "merged" and "REQUIREMENTS.md row is missing" in st.get("note", "")
    assert (repo / "feature.txt").exists() and not _req_briefs(root)
    assert "REQUIREMENTS.md row is missing" in (root / "LANDING.md").read_text()
    _branch(root, repo, "rqd", [("feature-ok.txt", "ok\n"), ("REQUIREMENTS.md", "| feature | state |\n| new | unverified |\n")])
    M.run_tick(root=root, cfg=_req_cfg(repo), now=time.time() + 1)
    st = train_state(root, "lane/rqd-swarm")
    assert st["state"] == "merged" and "REQUIREMENTS.md row is missing" not in st.get("note", "")
    assert (repo / "feature-ok.txt").exists()


def _req_briefs(root):
    return sorted(p.name for p in (pathlib.Path(root) / "queue").glob("req-*.md"))


def test_a_branch_recorded_as_requirements_stale_is_tried_again_and_lands(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("REQUIREMENTS.md", "| feature | state |\n")])
    _branch(root, repo, "rs", [("feature.txt", "feature\n")])
    (root / "train.json").write_text(json.dumps({"branches": {"lane/rs-swarm": {
        "state": "requirements-stale", "res_id": "req-rs", "res_kind": "requirements", "req_id": "req-rs"}}}))
    M.run_tick(root=root, cfg=_req_cfg(repo), now=time.time())
    st = train_state(root, "lane/rs-swarm")
    assert st["state"] == "merged" and "REQUIREMENTS.md row is missing" in st.get("note", "")
    assert (repo / "feature.txt").exists() and not _req_briefs(root)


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
        monkeypatch.setattr(train, "_run_tests", lambda cmd, wt, cap=None: (act(), (True, ""))[1])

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
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(sandbox, "run_job", lambda *a, **k: (hang.wait(10), (0, "late", b"", b""))[1])
    monkeypatch.setattr(testrun, "GRACE_S", 0.1); monkeypatch.setattr(testrun, "_limit", lambda cap=None: 0)
    monkeypatch.setattr(agent37, "create", lambda job: "box")
    monkeypatch.setattr(agent37, "release", lambda did: None)
    monkeypatch.setattr(agent37, "delete", gone.append)
    try:
        M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 3600}, now=time.time())
    finally:
        hang.set()
    assert train_state(root, "lane/hz-swarm")["state"] == "test-timeout" and gone == ["box"]
    calls = []
    monkeypatch.setattr(sandbox, "run_job", lambda *a, **k: calls.append(1) or (0, "ran", b"", b""))
    out = M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 3600}, now=time.time() + 1)
    assert not calls and "test-timeout on the same main and branch" in out, out
    with open(root / ".train.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_swarm_land_lands_only_through_the_train(swarm_stack, tmp_path):
    """The manual command cannot merge a red or unreviewed branch."""
    import os
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(root, repo, "x")

    def land(test):
        return swarm_land(repo, "lane/x-swarm", test, root)

    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))
    assert land("true").returncode != 0 and not (repo / "b.txt").exists(), "unreviewed"
    ready(root, "x")
    assert land("false").returncode != 0 and not (repo / "b.txt").exists(), "red test"
    ok = land("true")
    assert ok.returncode == 0 and (repo / "b.txt").exists(), ok.stdout + ok.stderr


def test_swarm_land_waits_when_the_train_is_busy(swarm_stack, tmp_path):
    import os
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "w", [("b.txt", "feature\n")])
    add_worktree(root, repo, "w")
    ready(root, "w")
    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))
    lock = open(root / ".train.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with lock:
        r = swarm_land(repo, "lane/w-swarm", "true", root, sleep=lambda s: lock.close())
    assert "merge train busy" in r.stdout and r.returncode == 0 and (repo / "b.txt").exists(), r.stdout + r.stderr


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


def test_the_brief_done_in_flight_cases(swarm_stack, tmp_path, monkeypatch):
    """sw-train-bugs4-1222 (ported 0102): a done brief is not done while a continuation
    of the same base is queued/taken; numbered retries (-retry2/-r2) are continuations.
    A -t<date> suffix is another day's job (branch._base_tid), so it is not asserted here."""
    from swarm.core.landing import branch, resolve
    M, root, repo = _train(swarm_stack, tmp_path)
    monkeypatch.setattr(resolve, "_BASE_TID", lambda tid: branch._base_tid(tid, root))
    (root / "queue-merged").mkdir(exist_ok=True)
    (root / "done" / "res-bd.md").write_text("done\n")
    for d in ("queue", "taken"):
        (root / d / "res-bd-cont.md").write_text("continued\n")
        assert not M._brief_done(root, "res-bd"), f"{d}/res-bd-cont is in flight"
        (root / d / "res-bd-cont.md").unlink()
    assert M._brief_done(root, "res-bd"), "done with no continuation in flight"
    (root / "queue" / "res-x-cont.md").write_text("continued\n")
    (root / "done" / "res-x-retry.md").write_text("done\n")
    assert not M._brief_done(root, "res-x-retry"), "res-x-retry is not done while res-x-cont is queued"
    (root / "queue" / "res-x-cont.md").unlink()
    assert M._brief_done(root, "res-x-retry"), "res-x-retry is done once no continuation is in flight"
    for s in ("retry2", "r2"):
        (root / "queue" / f"res-bd-{s}.md").write_text("queued\n")
        assert not M._brief_done(root, "res-bd"), f"queued res-bd-{s} is in flight"
        (root / "queue" / f"res-bd-{s}.md").unlink()
        (root / "done" / f"res-y-{s}.md").write_text("done\n")
        assert M._brief_done(root, "res-y"), f"done res-y-{s} finishes the base"
        (root / "done" / f"res-y-{s}.md").unlink()
    (root / "STATUS.tsv").write_text("x\tl\tres-st-retry2\tok\n")
    assert M._brief_done(root, "res-st"), "the retry2 STATUS row closes it"


def test_a_stale_queued_resolver_drop_marks_only_the_resolver_branch(swarm_stack, tmp_path):
    """A queued resolver names the build branch it was meant to resolve; dropping the stale resolver must not drop that live target branch."""
    from swarm.core import history
    from swarm.core.landing.resolve import _resolver_live
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "feat", [("feat.txt", "feature\n")])
    q = root / "queue" / "res-feat.md"
    q.write_text(f"cwd: {repo}\nlane: any\nResolve the rebase conflict of lane/feat-swarm onto main (merge train, attempt 1/1).\nBranch intent (brief feat):\nadd feat\nConflicting files: feat.txt\n")
    history.append(history.status_file(root), history.ts_stamp(), "feat", "-", "dropped", "operator: superseded")

    _resolver_live(root, repo, "repo")

    assert not q.exists() and (root / "done" / "res-feat.md").exists()
    rows = (root / "dropped.tsv").read_text().splitlines()
    assert any(r.startswith("lane/res-feat-swarm\toperator: target lane/feat-swarm already dropped\t") for r in rows), rows
    assert not any(r.startswith("lane/feat-swarm\t") for r in rows), rows


def test_root_REPORT_md_is_never_merged(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("REPORT.md", "main report\n")])
    _branch(root, repo, "rp", [("REPORT.md", "job report\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/rp-swarm")["state"] == "report-only"
    assert (repo / "REPORT.md").read_text() == "main report\n"


def test_audit_report_branch_is_report_only_but_a_mixed_branch_lands_its_code_not_its_job_reports(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "au", [("SEO_AUDIT_1224.md", "audit\n"), ("DESIGN_AUDIT_1224.md", "audit\n"),
                               ("design-audit-1224/companies/1280-light.png", "png\n")])
    _branch(root, repo, "mx", [("feature.txt", "feature\n"), ("docs/guide.md", "# Guide\n"),
                               ("docs/assets/logo.png", "png\n"), ("OTHER_AUDIT_1225.md", "audit\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/au-swarm")["state"] == "report-only"
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert not any(n in names for n in ("SEO_AUDIT_1224.md", "DESIGN_AUDIT_1224.md", "design-audit-1224/companies/1280-light.png"))
    assert train_state(root, "lane/mx-swarm")["state"] == "merged"
    for path in ("feature.txt", "docs/guide.md", "docs/assets/logo.png"):
        assert path in names, path
    assert "OTHER_AUDIT_1225.md" not in names, "a root-level job report must not reach main"
    assert "OTHER_AUDIT_1225.md" in out, "one clear line must name the file kept off main"


def test_unrequested_report_prefix_and_reports_copies_stay_off_main(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "pf", [("feature.txt", "feature\n"),
                               ("REVIEW-rv-merged-sw-dispatchbench-641613.md", "rv\n"),
                               ("REPORT-pr943.md", "rep\n"),
                               ("freshness-badge-audit-report.md", "audit report\n"),
                               ("pair-stray-reports-1231-review.md", "review\n"),
                               ("slip-check-2026-12-31.md", "check\n"),
                               ("reports/FIX_band.md", "fix\n"),
                               ("reports/REVIEW_merged-sw-x.md", "rv\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/pf-swarm")["state"] == "merged"
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "feature.txt" in names
    for f in ("REVIEW-rv-merged-sw-dispatchbench-641613.md", "REPORT-pr943.md",
              "freshness-badge-audit-report.md", "pair-stray-reports-1231-review.md", "slip-check-2026-12-31.md",
              "reports/FIX_band.md", "reports/REVIEW_merged-sw-x.md"):
        assert f not in names, f
    assert "REVIEW-rv-merged-sw-dispatchbench-641613.md" in out, "one clear line must name the file kept off main"


def test_a_real_docs_change_under_docs_audit_is_not_sunk(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "da", [("docs/audit/overview.md", "# Audit\n"), ("docs/audit/diagram-1224/flow.png", "png\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert train_state(root, "lane/da-swarm")["state"] == "merged"
    assert "docs/audit/overview.md" in names and "docs/audit/diagram-1224/flow.png" in names


def test_a_root_job_report_the_brief_asked_for_lands(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    (root / "done" / "rr.md").write_text(f"cwd: {repo}\nlane: any\noutput: SEO_AUDIT_1224.md\n\nWrite the report.\n")
    _branch(root, repo, "rr", [("SEO_AUDIT_1224.md", "asked for\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert train_state(root, "lane/rr-swarm")["state"] == "merged"
    assert "SEO_AUDIT_1224.md" in names


def test_priv_report_is_report_only_but_a_brief_requested_tracked_report_lands(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "pr", [("priv_reports/leak.md", "private\n")])
    (root / "done" / "tr.md").write_text(f"cwd: {repo}\nlane: any\noutput: reports/TRACKED_REPORT.md\n\nWrite the tracked report.\n")
    _branch(root, repo, "tr", [("reports/TRACKED_REPORT.md", "asked for\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/pr-swarm")["state"] == "report-only"
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "priv_reports/leak.md" not in names
    assert train_state(root, "lane/tr-swarm")["state"] == "merged"
    assert "reports/TRACKED_REPORT.md" in names


def test_a_landed_review_fix_takes_the_configured_identity_not_the_job_author(swarm_stack, tmp_path, monkeypatch):
    """A review fix made by a job (author s@s) lands with the configured git.commit_email as author and committer, never the host's own address."""
    from swarm.core import config
    monkeypatch.setattr(config, "_parsed", lambda *a, **k: {"git": {"commit_email": "123+owner@users.noreply.github.com"}})
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "rvid", [("f.txt", "build\n")])
    git(repo, "branch", "lane/rv-rvid-rq-swarm", "lane/rvid-swarm")
    git(repo, "checkout", "-q", "lane/rv-rvid-rq-swarm")
    (repo / "f.txt").write_text("fixed\n"); git(repo, "commit", "-qam", "review fix", env={"GIT_AUTHOR_NAME": "s", "GIT_AUTHOR_EMAIL": "s@s"})
    git(repo, "checkout", "-q", "main")
    ready(root, "rvid")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "f.txt").read_text() == "fixed\n"
    assert git(repo, "log", "-1", "--format=%ae|%ce", "--grep=review fix", "main").strip() == "123+owner@users.noreply.github.com|123+owner@users.noreply.github.com"


def test_a_review_branch_with_code_commits_lands_the_fix_not_the_builders_sha(swarm_stack, tmp_path):
    """12-25: fx-581b landed the builder sha without the review branch's code fix; a report-only review branch still lands the builder sha."""
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "rvfix", [("f.txt", "build\n")])
    git(repo, "branch", "lane/rv-rvfix-rq-swarm", "lane/rvfix-swarm")
    git(repo, "checkout", "-q", "lane/rv-rvfix-rq-swarm")
    (repo / "f.txt").write_text("fixed\n"); git(repo, "commit", "-qam", "review fix")
    git(repo, "checkout", "-q", "main")
    ready(root, "rvfix")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "f.txt").read_text() == "fixed\n"
    assert train_state(root, "lane/rvfix-swarm")["state"] == "merged"

    _branch(root, repo, "rprep", [("g.txt", "build\n")])
    git(repo, "branch", "lane/rv-rprep-rq-swarm", "lane/rprep-swarm")
    git(repo, "checkout", "-q", "lane/rv-rprep-rq-swarm")
    (repo / "reports").mkdir(exist_ok=True)
    (repo / "reports" / "RV_rprep.md").write_text("review\n")
    git(repo, "add", "reports/RV_rprep.md"); git(repo, "commit", "-qm", "review report")
    git(repo, "checkout", "-q", "main")
    ready(root, "rprep")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    assert (repo / "g.txt").read_text() == "build\n"
    assert not (repo / "reports" / "RV_rprep.md").exists()
    assert train_state(root, "lane/rprep-swarm")["state"] == "merged"

@pytest.mark.parametrize("tid", ["x-retry2", "x-r2", "x-t2", "x-r2-retry2-cont"])
def test_review_owner_inherited_by_numbered_jobs(swarm_stack, tid):
    root = swarm_stack({"plain": lane()}).root
    from swarm.addons import unlanded
    from swarm.core import reviews

    (root / "done" / "x.md").write_text("review: owner\nBuild.\n")
    (root / "queue" / f"{tid}.md").write_text("review: none\nContinue.\n")
    assert branch._review_owner(root, tid)
    assert unlanded._review_owner(root, tid)
    assert reviews.brief_review(tid, root) == "owner"


def test_review_owner_branch_never_lands_and_its_resolver_carries_owner(swarm_stack, tmp_path):
    """review: owner is never merged by the train; status names its owner; a resolve brief for it keeps review: owner."""
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    for tid in ("ow", "oc"):
        (root / "done" / f"{tid}.md").write_text(f"cwd: {repo}\nreview: owner\nDo the work.\n")
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tplain\t{tid}\tok\n")
    _branch(root, repo, "ow", [("w.txt", "feature\n")])
    _branch(root, repo, "oc", [("c.txt", "theirs\n" + LINES[3:])])
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "lane/ow-swarm: tested, waits for its owner" in out, out
    assert train_state(root, "lane/ow-swarm")["state"] == "tested" and not (repo / "w.txt").exists(), "owner branch must not merge"
    assert "review: owner\n" in (root / "queue" / "res-oc.md").read_text(), "resolver must carry review: owner"
    line = branch.status_line(root, 0, land_cfg(repo))
    assert "awaiting owner 1" in line and "awaiting review 0" in line, line
    from swarm.addons import land_share as L
    scan = L.tested(root, time.time(), land_cfg(repo))
    assert scan["counts"].get("waits for its owner") == 1 and not scan["rows"], scan
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    assert not (repo / "w.txt").exists() and not (repo / "c.txt").read_text().startswith("theirs"), "owner work stays unlanded"


def test_an_unreviewed_review_branch_with_code_commits_is_refused(swarm_stack, tmp_path):
    """12-25: a review branch the landing does not take may not carry code commits either; the taken fix still travels."""
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "nt", [("f.txt", "build\n")])
    git(repo, "branch", "lane/rv-nt-swarm", "lane/nt-swarm")
    git(repo, "checkout", "-q", "lane/rv-nt-swarm")
    (repo / "f.txt").write_text("fixed\n"); git(repo, "commit", "-qam", "review fix")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "lane/rv2-nt-swarm", "lane/nt-swarm")
    git(repo, "checkout", "-q", "lane/rv2-nt-swarm")
    (repo / "g.txt").write_text("stray code\n"); git(repo, "add", "g.txt"); git(repo, "commit", "-qm", "unreviewed code")
    git(repo, "checkout", "-q", "main")
    ready(root, "nt")
    before = git(repo, "rev-parse", "main")
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "code commits not taken" in out, out
    assert git(repo, "rev-parse", "main") == before, "the landing must be refused"
    assert train_state(root, "lane/nt-swarm")["state"] == "rv-conflict"


def test_a_report_only_branch_is_refused_as_that_before_any_other_gate(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "rpo", [("reports/RV_rpo.md", "review report\n")])
    from swarm.core.landing import train as T
    monkeypatch.setattr(T, "_tree_gate", lambda *a, **k: "tree differs")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/rpo-swarm")["state"] == "report-only"


def test_report_only_build_still_takes_its_review_code_commits(swarm_stack, tmp_path):
    """A report-only build branch with a review fix that adds code must land the code, not stop as report-only before taking it."""
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "rpv", [("reports/RV_rpv.md", "review report\n")])
    add_worktree(root, repo, "rpv")
    git(repo, "branch", "lane/rv-rpv-swarm", "lane/rpv-swarm")
    git(repo, "checkout", "-q", "lane/rv-rpv-swarm")
    (repo / "tests").mkdir(); (repo / "tests" / "test_fix.py").write_text("def test_x(): pass\n")
    git(repo, "add", "tests/test_fix.py"); git(repo, "commit", "-qm", "review fix")
    git(repo, "checkout", "-q", "main")
    ready(root, "rpv")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/rpv-swarm")["state"] == "merged"
    names = git(repo, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "tests/test_fix.py" in names and "reports/RV_rpv.md" not in names


def test_a_report_only_brief_committing_a_root_report_file_is_skipped(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    (root / "done" / "chk.md").write_text(f"cwd: {repo}\nlane: any\nWrite nothing into the repo; a check only.\n")
    _branch(root, repo, "chk", [("ASKS_731_WRAPPED_LABEL.md", "report\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/chk-swarm")["state"] == "report-only", out
    assert "report-only" in out and "ASKS_731_WRAPPED_LABEL.md" not in git(repo, "ls-tree", "-r", "--name-only", "main")


def test_a_docs_build_is_never_skipped_as_report_only(tmp_path):
    from swarm.core.landing import branch as B
    repo = tmp_path / "r"; repo.mkdir()
    git(repo, "init", "-q", "-b", "main"); git(repo, "config", "user.email", "t@t"); git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("a\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "base")
    def branch(name, path):
        git(repo, "checkout", "-q", "-B", name, "main"); (repo / path).parent.mkdir(exist_ok=True); (repo / path).write_text("new\n")
        git(repo, "add", "-A"); git(repo, "commit", "-qm", name); return name
    skipped = lambda br, brief: B._report_only_branch(str(repo), br, "main", brief=brief)
    edited, page, named, note = branch("e", "README.md"), branch("p", "docs/guide.md"), branch("n", "GUIDE.md"), branch("x", "FINDINGS_X.md")
    assert not skipped(edited, "Document flag X, no code change.") and not skipped(page, "Write a page on X, no code change.")
    assert not skipped(named, "Write the guide, no code change.") and not skipped(note, "Document X.\nrun: grep -q X README.md\n")
    guide = branch("c", "CONTRIBUTING.md")
    for brief in ("Document how to contribute, no code change.", "Document how to contribute; write nothing in src/.", "Document how to contribute and the read-only review workflow."):
        assert not skipped(guide, brief), brief
    assert skipped(note, "Read-only audit of X. Commit nothing.")


def test_train_tests_the_branch_with_the_reviewers_commit(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "rvt", [("f.txt", "build\n")])
    git(repo, "branch", "lane/rv-rvt-swarm", "lane/rvt-swarm")
    git(repo, "checkout", "-q", "lane/rv-rvt-swarm")
    (repo / "f.txt").write_text("fixed\n"); git(repo, "commit", "-qam", "review fix")
    git(repo, "checkout", "-q", "main")
    ready(root, "rvt")
    out = M.run_tick(root=root, cfg=land_cfg(repo, "grep -q fixed f.txt"), now=time.time())
    assert train_state(root, "lane/rvt-swarm")["state"] == "merged", out
    assert (repo / "f.txt").read_text() == "fixed\n"


def test_live_hook_owner_lands(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path, [("hook file.py", "old\n")])
    from swarm.addons import land_share as L
    _branch(root, repo, "hook", [("hook file.py", "new\n")])
    _branch(root, repo, "other", [("other.txt", "ok\n")])
    (root / "done" / "hook.md").write_text("by: hook-desk\n")
    (tmp_path / "link").symlink_to(repo / "hook file.py")
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("SWARM_CLAUDE_SETTINGS", str(settings))
    command = f'timeout 5 python3 "{tmp_path}/link"'
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}))
    posts = []
    monkeypatch.setattr(notify, "post_bus", lambda msg, key, to: posts.append((msg, key, to)) or True)
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "hook file.py").read_text() == "old\n", out
    assert "live hook file: owner lands" in out and (repo / "other.txt").exists()
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    row = dict(repo=str(repo), name="repo", wait=[dict(info="lane/hook-swarm", tested=True, at=time.time())])
    monkeypatch.setattr(L, "policy", lambda *a: "pr_only")
    assert not L.owners(root, [row], {str(repo): "main"}, time.time(), lambda *a: True)
    assert len(posts) == 1 and posts[0][2] == "hook-desk" and "live hook file: owner lands" in posts[0][0]


@pytest.mark.parametrize("contents", [None, "{broken", '{"hooks":null}'])
def test_bad_hook_settings_allow_landing(swarm_stack, tmp_path, monkeypatch, contents):
    M, root, repo = _train(swarm_stack, tmp_path)
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("SWARM_CLAUDE_SETTINGS", str(settings))
    if contents: settings.write_text(contents)
    _branch(root, repo, "ok", [("hook.py", "ok\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert (repo / "hook.py").exists()


def test_review_hook_stays_unmerged(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path, [("hook.py", "old\n")])
    make_branch(repo, "build", [("hook.py", "build\n")])
    make_branch(repo, "rv-build-rq", [("hook.py", "new\n")], base="lane/build-swarm")
    git(repo, "checkout", "-q", "main")
    add_worktree(root, repo, "build")
    ready(root, "build")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SWARM_CLAUDE_SETTINGS", "~/settings.json")
    def install_hook(cmd, wt, cap=None):
        (tmp_path / "settings.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": "python3 -I ~/repo/hook.py"}]}]}}))
        return True, ""

    monkeypatch.setattr(M, "_run_tests", install_hook)
    monkeypatch.setattr(notify, "post_bus", lambda *a, **kw: True)
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "live hook file: owner lands" in out
    assert (repo / "hook.py").read_text() == "old\n"


def test_behaviour_hook_lands_guard_stays_held(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path, [("style-lint.py", "old\n"), ("guard.py", "old\n")])
    _branch(root, repo, "bh", [("style-lint.py", "new\n")])
    _branch(root, repo, "gd", [("guard.py", "new\n")])
    _branch(root, repo, "ts", [("tabs/stop.py", "new\n")])
    _branch(root, repo, "bare", [("hooks/stop.py", "new\n")])
    settings = tmp_path / "settings.json"
    monkeypatch.setenv("SWARM_CLAUDE_SETTINGS", str(settings))
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
        {"command": f"python3 {repo}/style-lint.py"},
        {"command": f"python3 {repo}/guard.py"},
        {"command": f"python3 {repo}/tabs/stop.py"},
        {"command": f"python3 {repo}/hooks/stop.py"}]}]}}))
    monkeypatch.setattr(notify, "post_bus", lambda *a, **kw: True)
    out = M.run_tick(root=root, cfg=land_cfg(repo) | {"behaviour_files": ["style-lint.py", "tabs/stop.py"]}, now=time.time())
    assert (repo / "style-lint.py").read_text() == "new\n", out
    assert (repo / "tabs" / "stop.py").read_text() == "new\n", out
    assert (repo / "guard.py").read_text() == "old\n", out
    assert not (repo / "hooks" / "stop.py").exists(), out
    assert "live hook file: owner lands" in out


def _seed_waiting(root, repo, branch, files="c.txt", since=None):
    p = root / "train.json"
    st = json.loads(p.read_text()) if p.exists() else {"branches": {}}
    st["branches"][branch] = {"state": "waiting-resolver", "repo": str(repo), "tid": branch[5:-5], "job_tid": branch[5:-5], "attempts": 0, "note": f"conflict: {files}", "since": since}
    p.write_text(json.dumps(st))


def _seed_state(root, branch, **kw):
    p = root / "train.json"
    st = json.loads(p.read_text()) if p.exists() else {"branches": {}}
    st["branches"][branch] = kw
    p.write_text(json.dumps(st))


def _seed_done(root, name, text="brief\n"):
    (root / "done" / f"{name}.md").write_text(text)


@pytest.mark.parametrize("mode", ["drop", "newest-drop", "second-review", "lockfile"])
def test_a_resolved_branch_the_policy_vetoes_is_not_reentered(swarm_stack, tmp_path, mode):
    routing = {"review": {"count": 2}} if mode == "second-review" else None
    M, root, repo = _train(swarm_stack, tmp_path, routing=routing)
    edits = {"lockfile": [("uv.lock", "version = 1\n")]}.get(mode, [("f.txt", "x\n")])
    branch = make_branch(repo, "aa", edits)
    _seed_done(root, "res-aa")
    _seed_state(root, branch, state="resolving", res_id="res-aa", repo=str(repo), job_tid="aa", tid="aa")
    if mode == "drop":
        ready(root, "aa", verdict="land")
        (root / "out" / "rv2-aa.plain.log").write_text("VERDICT: drop\n")
    elif mode == "newest-drop":
        _seed_done(root, "rv-aa", f"commit: {git(repo, 'rev-parse', 'main')}\n")
        _seed_done(root, "rv2-aa", f"commit: {git(repo, 'rev-parse', branch)}\n")
        drop = ready(root, "aa", verdict="drop")
        land = root / "out" / "rv2-aa.plain.log"
        land.write_text("VERDICT: land\n")
        (root / "out" / "rv2-aa.reviewed").write_text(git(repo, "rev-parse", branch) + "\n")
        os.utime(land, (time.time() - 100,) * 2)
        os.utime(drop, (time.time(),) * 2)
    elif mode == "second-review":
        ready(root, "aa", verdict="land")
        _seed_done(root, "rv2-aa")
    else:
        ready(root, "aa", verdict="land")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert not (repo / "f.txt").exists() and not (repo / "uv.lock").exists(), "vetoed resolved branch was merged"
    assert train_state(root, branch).get("state") != "merged"
    if mode == "second-review": assert "waits for its second review" in train_state(root, branch).get("note", "")


def test_a_scoped_pass_ignores_other_repos_waiting_and_resolving_rows(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    other = mkrepo(tmp_path / "repoB")
    _branch(root, repo, "aa", [("a.txt", "a\n")])
    branchB = make_branch(other, "bb", [("b.txt", "b\n")])
    ready(root, "bb", verdict="land")
    _seed_done(root, "res-bb")
    _seed_state(root, branchB, state="resolving", res_id="res-bb", repo=str(other), job_tid="bb", tid="bb")
    _seed_waiting(root, other, "lane/goneB-swarm")
    cfg = land_cfg(repo) | {"auto": [str(repo), str(other)], "tests": {repo.name: "true", other.name: "true"}}
    M.run_tick(root=root, cfg=cfg, now=time.time(), only_repo=repo, only_branch="lane/aa-swarm")
    assert train_state(root, "lane/aa-swarm").get("state") == "merged"
    assert not (other / "b.txt").exists() and train_state(root, branchB).get("state") == "resolving"
    assert train_state(root, "lane/goneB-swarm").get("state") == "waiting-resolver"


def _taken(root, repo, rid, files):
    (root / "taken").mkdir(parents=True, exist_ok=True)
    (root / "taken" / f"{rid}.md").write_text(f"cwd: {repo}\nlane: any\nConflicting files: {files}\nLast line: REPORT: sha\n")


def test_a_waiting_resolver_row_whose_branch_is_gone_gets_a_terminal_state(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _seed_waiting(root, repo, "lane/gone-swarm")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/gone-swarm")["state"] == "gone"


def test_a_waiting_resolver_row_for_a_dropped_branch_is_parked_not_left_waiting(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    _branch(root, repo, "dd", [("c.txt", "dd\n" + LINES[3:])])
    _seed_waiting(root, repo, "lane/dd-swarm")
    (root / "dropped.tsv").write_text("lane/dd-swarm\t-\tdropped\n")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/dd-swarm")["state"] == "parked"


def test_resolvers_on_disjoint_files_run_side_by_side_up_to_three_per_repo(swarm_stack, tmp_path):
    from swarm.core.landing.resolve import _resolver_live
    M, root, repo = _train(swarm_stack, tmp_path)
    _taken(root, repo, "res-a", "c.txt")
    assert _resolver_live(root, repo, "x", files={"d.txt"}) is False
    assert _resolver_live(root, repo, "x", files={"c.txt", "e.txt"}) is True
    _taken(root, repo, "res-b", "e.txt")
    assert _resolver_live(root, repo, "x", files={"f.txt"}) is False
    _taken(root, repo, "res-c", "g.txt")
    assert _resolver_live(root, repo, "x", files={"h.txt"}) is True


def test_the_oldest_waiting_conflict_takes_the_free_repo_slot(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    for tid in ("aa", "bb", "cc"):
        _branch(root, repo, tid, [("c.txt", f"{tid}\n" + LINES[3:])])
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    _seed_waiting(root, repo, "lane/aa-swarm", since=2000000000)
    _seed_waiting(root, repo, "lane/bb-swarm", since=1000)
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert len(res_briefs(root)) == 1
    assert "lane/bb-swarm" in (root / "queue" / res_briefs(root)[0]).read_text()
    assert train_state(root, "lane/aa-swarm")["state"] == "waiting-resolver"
    assert train_state(root, "lane/cc-swarm")["state"] == "waiting-resolver"


@pytest.mark.parametrize("ahead", [False, True])
def test_live_hook_branch_base(swarm_stack, tmp_path, monkeypatch, ahead):
    M, root, repo = _train(swarm_stack, tmp_path, [("hook.py", "old\n")])
    monkeypatch.setattr(notify, "post_bus", lambda *a, **kw: True)
    git(repo, "branch", "-m", "master")
    old = git(repo, "rev-parse", "HEAD").strip()
    _move_main(repo, "hook.py", "landed\n")
    git(repo, "remote", "add", "origin", str(tmp_path / "offline.git"))
    git(repo, "update-ref", "refs/remotes/origin/master", old if ahead else "HEAD")
    make_branch(repo, "other", [("other.txt", "ok\n")], base="master")
    make_branch(repo, "hook", [("hook.py", "changed\n")], base="master")
    git(repo, "checkout", "-q", "--detach")
    if not ahead:
        git(repo, "branch", "-f", "master", old)
    assert not M._live_hook_hold(root, repo, "lane/other-swarm", files={"hook.py"})
    assert not M._live_hook_hold(root, repo, "lane/other-swarm", "origin/master", files={"hook.py"})
    assert M._live_hook_hold(root, repo, "lane/hook-swarm", files={"hook.py"})


def _asked_to_resolve(swarm_stack, tmp_path, verdict):
    """aa conflicts with main and its resolver res-aa has been queued."""
    M, root, repo = _train(swarm_stack, tmp_path, [("c.txt", LINES)])
    make_branch(repo, "aa", [("c.txt", "theirs\n" + LINES[3:])]); add_worktree(root, repo, "aa")
    if verdict: ready(root, "aa", verdict)
    else:
        with open(root / "STATUS.tsv", "a") as f: f.write("00:00Z\tplain\taa\tok\tx\n")
    _move_main(repo, "c.txt", "mine\n" + LINES[3:])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert res_briefs(root) == ["res-aa.md"]
    return M, root, repo


def _resolver_finishes(root, repo, start):
    wt = root.parent / "reswt"
    git(repo, "worktree", "add", "-q", "-b", "lane/res-aa-swarm", str(wt), start)
    git(wt, "merge", "-q", "--no-commit", "main", check=False)
    (wt / "c.txt").write_text("merged\n" + LINES[3:]); git(wt, "add", "c.txt"); git(wt, "commit", "-qm", "resolve")
    (root / "queue" / "res-aa.md").rename(root / "done" / "res-aa.md")


def test_a_resolve_of_older_commits_never_lands_for_the_newer_branch(swarm_stack, tmp_path):
    """Commits reviewed after the resolve was asked for were left out of main while the row read merged."""
    M, root, repo = _asked_to_resolve(swarm_stack, tmp_path, "land")
    old = git(repo, "rev-parse", "lane/aa-swarm").strip()
    wt = root / "work" / "aa"
    (wt / "fix.txt").write_text("fix\n"); git(wt, "add", "fix.txt"); git(wt, "commit", "-qm", "review fix")
    ready(root, "aa", "land")
    _resolver_finishes(root, repo, old)
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    row, files = train_state(root, "lane/aa-swarm"), git(repo, "ls-tree", "--name-only", "main").split()
    assert ("fix.txt" in files) == (row["state"] == "merged") and ("fix.txt" in files or git(repo, "show", "main:c.txt").startswith("mine")), row


@pytest.mark.parametrize("verdict", ["drop", None])
def test_a_resolve_of_an_unreviewed_branch_does_not_land_when_that_branch_is_renamed(swarm_stack, tmp_path, verdict):
    M, root, repo = _asked_to_resolve(swarm_stack, tmp_path, None)
    if verdict: ready(root, "aa", verdict)
    git(repo, "branch", "-m", "lane/aa-swarm", "held/aa")
    _resolver_finishes(root, repo, "held/aa")
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time() + 1)
    assert git(repo, "show", "main:c.txt").startswith("mine")


def test_a_commit_made_while_the_verdicts_are_read_stops_the_merge(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "aa", [("x.txt", "aa")])
    rows = M._ready_rows

    def rows_then_commit(*a):
        out, wt = rows(*a), root / "work" / "aa"
        (wt / "late.txt").write_text("x"); git(wt, "add", "late.txt"); git(wt, "commit", "-qm", "late")
        return out

    monkeypatch.setattr(M, "_ready_rows", rows_then_commit)
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "late.txt" not in git(repo, "ls-tree", "--name-only", "main").split()


@pytest.mark.parametrize("during", ["commit", "drop"])
def test_a_commit_or_drop_verdict_during_the_tests_stops_the_merge(swarm_stack, tmp_path, during):
    M, root, repo = _train(swarm_stack, tmp_path)
    make_branch(repo, "aa", [("x.txt", "aa")]); add_worktree(root, repo, "aa"); ready(root, "aa")
    late = f"cd {root}/work/aa && echo late > late.txt && git add late.txt && git commit -qm late" if during == "commit" \
        else f"sleep 0.1; echo 'VERDICT: drop' > {root}/out/rv-aa.plain.log"
    M.run_tick(root=root, cfg=land_cfg(repo, f"[ -e {tmp_path}/once ] || {{ touch {tmp_path}/once; ( {late} ); }}"), now=time.time())
    assert (tmp_path / "once").exists()
    assert "x.txt" not in git(repo, "ls-tree", "--name-only", "main").split()
def test_swarm_land_waits_for_a_busy_train(swarm_stack, tmp_path):
    """swarm-land waits out a busy merge train instead of failing for a manual retry."""
    from conftest import point_root
    from swarm.core.landing import train as M
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    ready(st.root, "x")

    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))

    lock = st.root / ".train.lock"
    fh = open(lock, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with fh:   # the other pass ends while swarm-land waits
        ok = swarm_land(repo, "lane/x-swarm", "true", st.root, sleep=lambda s: fcntl.flock(fh, fcntl.LOCK_UN))
    assert ok.returncode == 0 and ok.stdout.count("merge train busy") == 1, ok.stdout + ok.stderr
    assert (repo / "b.txt").exists(), "the branch landed after the wait"


def _lock_holder(path):
    code = (
        "import fcntl, sys\n"
        f"f = open({str(path)!r}, 'a')\n"
        "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "sys.stdin.read()\n"
    )
    import subprocess as _sp
    import sys as _sys
    proc = _sp.Popen([_sys.executable, "-c", code], stdin=_sp.PIPE, stdout=_sp.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def test_record_dropped_rb_waits_for_the_train_lock_and_writes_atomically(tmp_path):
    from swarm.core.landing import batch as B
    holder = _lock_holder(tmp_path / ".train.lock")
    done = threading.Event()
    t = threading.Thread(target=lambda: (B.record_dropped_rb(tmp_path, "repo", {"lane/x-swarm": "tip1"}), done.set()))
    try:
        t.start()
        assert not done.wait(0.3), "record_dropped_rb wrote train.json while another process held the train lock"
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
        t.join(timeout=10)
    assert done.is_set()
    state = json.loads((tmp_path / "train.json").read_text())
    assert state["dropped_rb"] == {"repo\0lane/x-swarm": "tip1"}
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_record_dropped_rb_concurrent_processes_keep_every_update(tmp_path):
    import subprocess as _sp
    import sys as _sys
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from swarm.core.landing import batch\n"
        "root, n = sys.argv[2], sys.argv[3]\n"
        "for i in range(20):\n"
        "    batch.record_dropped_rb(root, f'repo{n}', {f'lane/b{i}-swarm': f'tip{i}'})\n"
    )
    procs = [_sp.Popen([_sys.executable, "-c", code, str(pathlib.Path(__file__).resolve().parents[1] / "src"), str(tmp_path), str(n)]) for n in range(4)]
    for p in procs:
        assert p.wait(timeout=30) == 0
    state = json.loads((tmp_path / "train.json").read_text())
    assert len(state["dropped_rb"]) == 80


def test_train_refreshes_land_ready_after_a_merge(swarm_stack, tmp_path):
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "aa", [("a.txt", "a\n")])
    (root / "LAND_READY.tsv").write_text("repo\tlane/aa-swarm\t1\tland\tnone\tREADY\t\n")
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert ": merged " in out, out
    assert "lane/aa-swarm" not in (root / "LAND_READY.tsv").read_text()


def test_a_closed_branch_still_marked_ready_is_cleared_without_a_merge(swarm_stack, tmp_path):
    """merged/empty must leave the READY column even when this pass merged nothing."""
    M, root, repo = _train(swarm_stack, tmp_path)
    br = make_branch(repo, "aa", [("a.txt", "a\n")])
    line = f"repo\t{br}\t1\tland\tnone\tREADY\t\n"
    (root / "LAND_READY.tsv").write_text(line)
    cfg = land_cfg(repo)
    stayed = M.Pass(root, cfg, time.time())
    stayed.st.setdefault("branches", {})[br] = {"state": "tested", "repo": str(repo), "note": "test pass"}
    stayed.results = [f"repo {br}: tested on the same main and branch"]
    stayed.finish()
    assert (root / "LAND_READY.tsv").read_text() == line
    closed = M.Pass(root, cfg, time.time())
    closed.st.setdefault("branches", {})[br] = {"state": "empty", "repo": str(repo), "note": "no change against main"}
    closed.results = [f"repo {br}: no change against main (not landed)"]
    closed.finish()
    rows = [c.split("\t") for c in (root / "LAND_READY.tsv").read_text().splitlines()]
    assert not any(len(c) > 5 and c[1] == br and c[5] == "READY" for c in rows)

def test_ready_row_already_on_main_or_dropped_is_cleared_without_a_merge(swarm_stack, tmp_path):
    """A stale READY row for a branch merged outside the train or dropped leaves the table on a pass that merged nothing."""
    M, root, repo = _train(swarm_stack, tmp_path)
    _branch(root, repo, "aa", [("a.txt", "a\n")])
    _branch(root, repo, "bb", [("b.txt", "b\n")])
    (root / "LAND_READY.tsv").write_text(
        f"repo\tlane/aa-swarm\t1\tland\tnone\tREADY\t\nrepo\tlane/bb-swarm\t1\tland\tnone\tREADY\t\n")
    git(repo, "merge", "--no-edit", "lane/aa-swarm")
    with open(root / "dropped.tsv", "a") as fh:
        fh.write("lane/bb-swarm\tsuperseded-by:other\t-\n")
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert ": merged " not in out, out
    rows = [c.split("\t") for c in (root / "LAND_READY.tsv").read_text().splitlines()]
    assert not any(len(c) > 5 and c[1] in ("lane/aa-swarm", "lane/bb-swarm") and c[5] == "READY" for c in rows), rows

def test_union_merges_keep_one_requirements_row_from_the_incoming_branch(swarm_stack, tmp_path):
    """merge=union leaves the old and new row; the train lands one row per first cell, the incoming branch's version."""
    M, root, repo = _train(swarm_stack, tmp_path, [(".gitattributes", "REQUIREMENTS.md merge=union\n"),
                                                   ("REQUIREMENTS.md", "| requirement / feature | state |\n|---|---|\n| keep | old |\n")])
    _branch(root, repo, "aa", [("REQUIREMENTS.md", "| requirement / feature | state |\n|---|---|\n| keep | aa |\n")])
    _branch(root, repo, "bb", [("REQUIREMENTS.md", "| requirement / feature | state |\n|---|---|\n| keep | bb |\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "lane/aa-swarm: merged" in out and "lane/bb-swarm: merged" in out, out
    rows = [l for l in (repo / "REQUIREMENTS.md").read_text().splitlines() if l.startswith("| keep")]
    assert rows == ["| keep | bb |"], out


def test_owner_review_branch_takes_its_review_code_fixes_and_waits_for_owner(swarm_stack, tmp_path):
    """A review: owner branch whose review branch carries a land-verdict code fix is tested with it, not blocked as rv-conflict."""
    M, root, repo = _train(swarm_stack, tmp_path)
    (root / "done" / "owrv.md").write_text(f"cwd: {repo}\nreview: owner\nDo the work.\n")
    _branch(root, repo, "owrv", [("f.txt", "build\n")])
    git(repo, "checkout", "-q", "-b", "lane/rv-owrv-swarm", "lane/owrv-swarm")
    (repo / "f.txt").write_text("fixed\n"); git(repo, "commit", "-qam", "review fix")
    git(repo, "checkout", "-q", "main")
    ready(root, "owrv")
    out = M.run_tick(root=root, cfg=land_cfg(repo, "grep -q fixed f.txt"), now=time.time())
    assert "waits for its owner" in out, out
    assert train_state(root, "lane/owrv-swarm")["state"] == "tested", out


def test_dated_root_report_files_are_reports_not_leaks(swarm_stack, tmp_path):
    """A dated root report (12290317.md, unlanded-20261229.md) is a job report: report-only, not a code leak."""
    M, root, repo = _train(swarm_stack, tmp_path)
    from swarm.core import config
    cfg = json.loads(config.active_path().read_text())
    cfg["repos"]["private"] = ["~/code/secret-shop"]
    config.active_path().write_text(json.dumps(cfg))
    for tid, name in (("d8", "12290317.md"), ("u8", "unlanded-20261229.md")):
        _branch(root, repo, tid, [(name, "secret-shop\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo) | {"scan_repos": ["repo"]}, now=time.time())
    for tid in ("d8", "u8"):
        assert train_state(root, f"lane/{tid}-swarm")["state"] == "report-only", (tid, out)
    assert not (repo / "12290317.md").exists() and not (repo / "unlanded-20261229.md").exists()

def _orphan_rv(root, repo, tid, fixfile, verdict="land", parent_merged=True, edit="fix\n"):
    """lane/<tid>-swarm with its work landed on main, then a reviewer branch lane/rv-<tid>-swarm with one fix commit beyond it."""
    make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
    add_worktree(root, repo, tid)
    if parent_merged:
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "-m", f"land {tid}", f"lane/{tid}-swarm")
    git(repo, "checkout", "-q", "-b", f"lane/rv-{tid}-swarm", f"lane/{tid}-swarm")
    (repo / fixfile).write_text(edit)
    git(repo, "add", fixfile)
    git(repo, "commit", "-qm", f"reviewer fix {tid}")
    git(repo, "checkout", "-q", "main")
    ready(root, tid, verdict=verdict)


def test_a_land_verdict_rv_branch_with_fixes_beyond_the_reviewed_branch_lands(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" in out, out
    assert (repo / "fix.txt").read_text() == "fix\n"


@pytest.mark.parametrize("verdict", ["fix", "drop"])
def test_a_fix_or_drop_verdict_rv_branch_never_lands(verdict, swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt", verdict=verdict)
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" not in out, out
    assert not (repo / "fix.txt").exists()


def test_an_rv_branch_whose_reviewed_branch_still_lands_is_not_doubled(swarm_stack, tmp_path):
    """The parent is unmerged: its own landing takes the reviewer fixes onto it."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "aa.txt", parent_merged=False, edit="aa\nfix\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/aa-swarm: merged" in out or res_briefs(root), out
    assert "fix" in (repo / "aa.txt").read_text()


def _candidates(root, repo):
    from swarm.core.landing import ready
    return ready.rv_land_candidates(root, [repo], None)


def test_rv_land_candidates_list_only_land_verdict_orphans(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    rows = _candidates(root, repo)
    assert [r[1] for r in rows] == ["lane/rv-aa-swarm"], rows


def test_rv_land_candidates_never_list_fix_or_drop(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    for verdict, tid in (("fix", "bb"), ("drop", "cc")):
        repo = mkrepo(tmp_path / f"repo-{verdict}")
        _orphan_rv(root, repo, tid, "fix.txt", verdict=verdict)
        assert _candidates(root, repo) == [], verdict


def test_rv_land_candidates_skip_a_branch_whose_reviewed_branch_still_lands(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "aa.txt", parent_merged=False, edit="aa\nfix\n")
    assert _candidates(root, repo) == []


def test_rv_land_candidates_skip_a_fix_already_ported_to_main(swarm_stack, tmp_path):
    """The port resolved differently (other patch), but kept author time and subject."""
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    git(repo, "cherry-pick", "-n", "lane/rv-aa-swarm")
    (repo / "fix.txt").write_text("fix, adapted\n")
    git(repo, "add", "fix.txt")
    git(repo, "commit", "-qC", "lane/rv-aa-swarm")
    assert _candidates(root, repo) == []


def test_each_land_verdict_rv_branch_lands_its_own_fixes(swarm_stack, tmp_path):
    """A sibling reviewer branch's commits are its own: they are not taken onto or allowed to block another."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt", edit="fix1\n")
    git(repo, "checkout", "-q", "-b", "lane/rv2-aa-swarm", "lane/aa-swarm")
    (repo / "fix2.txt").write_text("fix2\n")
    git(repo, "add", "fix2.txt")
    git(repo, "commit", "-qm", "reviewer fix2 aa")
    git(repo, "checkout", "-q", "main")
    (root / "out" / "rv2-aa.lane-rv2-aa-swarm.log").write_text("VERDICT: land\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="true"), now=time.time())
    assert "lane/rv-aa-swarm: merged" in out, out
    assert "lane/rv2-aa-swarm: merged" in out, out
    assert (repo / "fix.txt").read_text() == "fix1\n"
    assert (repo / "fix2.txt").read_text() == "fix2\n"


def test_unlanded_rv_dry_run_includes_a_tested_repo_outside_the_landing_config(swarm_stack, tmp_path, capsys):
    import json
    root = swarm_stack({}).root
    repo = mkrepo(tmp_path / "repo")
    _orphan_rv(root, repo, "aa", "fix.txt")
    (root / "train.json").write_text(json.dumps({"branches": {"lane/other-swarm": {"state": "tested", "repo": str(repo)}}}))
    from swarm import cli
    cli.ROOT = root
    cli.cmd_unlanded_rv(None)
    out = capsys.readouterr().out
    assert "lane/rv-aa-swarm" in out and "count: 1" in out, out

# merged from test_hc_loadfix_1226.py
"""A test-runner raise is recorded beside the host's verdict."""
import subprocess


def _repo(tmp_path, monkeypatch):
    for k, v in dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t").items(): monkeypatch.setenv(k, v)
    r = tmp_path / "repo"; r.mkdir()
    subprocess.run(["git", "-C", str(r), "init", "-q", "-b", "main"], check=True)
    return r


def test_run_tests_records_a_runner_raise_beside_the_host_verdict(tmp_path, monkeypatch, capsys):
    from swarm.core.landing import testrun

    wt = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(testrun, "_ssh_test_enabled", lambda w: False)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(testrun.shutil, "which", lambda name: None)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_, cap=None: (host.append(cmd), (False, "host fail"))[1])
    def boom(cmd, wt_, cap=None):
        raise RuntimeError("sandbox pool full\nlease lost")
    monkeypatch.setattr(testrun, "_run_tests_sandbox", boom)
    ok, tail = testrun._run_tests("cmd", wt)
    assert ok is False
    assert "host fail (host)" in tail
    assert "sandbox runner failed: RuntimeError: sandbox pool full" in tail and "lease lost" not in tail
    assert host == ["cmd"]
    host.clear()
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_, cap=None: (host.append(cmd), (True, "host pass"))[1])
    assert testrun._run_tests("cmd", wt) == (True, "host pass") and host == ["cmd"]   # fall back as now
    assert capsys.readouterr().out.count("sandbox runner failed: RuntimeError: sandbox pool full") == 2   # said on a host pass too


def test_run_tests_runner_none_tail_keeps_today_behavior(tmp_path, monkeypatch):
    from swarm.core.landing import testrun

    wt = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(testrun, "_ssh_test_enabled", lambda w: False)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(testrun.shutil, "which", lambda name: None)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_, cap=None: host.append(cmd) or (True, "never"))
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd, wt_, cap=None: (None, "box test no progress for 1200 s (not tested)"))
    assert testrun._run_tests("cmd", wt) == (None, "box test no progress for 1200 s (not tested)")
    assert not host


def test_a_stale_base_resolver_id_fits_the_id_pattern_for_a_repo_name_with_uppercase(swarm_stack, tmp_path):
    from swarm import cli as sw
    from swarm.core.landing import train as M
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "Waterfront")
    (repo / "big.txt").write_text(LINES)
    git(repo, "add", "big.txt")
    git(repo, "commit", "-qm", "big")
    branch = make_branch(repo, "dd", [("big.txt", "keep\n")])
    add_worktree(st.root, repo, "dd")
    ready(st.root, "dd")
    M.run_tick(root=st.root, cfg=land_cfg(repo), now=time.time())
    assert train_state(st.root, branch)["state"] == "stale-base"
    briefs = sorted(p.stem for p in (st.root / "queue").glob("rb-*.md"))
    assert briefs and all(not sw.id_err(b) for b in briefs), briefs
    assert all("waterfront" in b and "Waterfront" not in b for b in briefs), briefs
