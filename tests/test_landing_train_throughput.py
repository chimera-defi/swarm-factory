"""Merge train throughput: READY branches stack even when reviewed, and a fast repo is not left behind a slow one."""
import json
import time

import pytest

from conftest import git, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state


def _reviewed_branch(root, repo, tid, path):
    make_branch(repo, tid, [(path, path + "\n")])
    add_worktree(root, repo, tid)
    git(repo, "checkout", "-q", "-b", f"lane/rv-{tid}-swarm", f"lane/{tid}-swarm")
    (repo / "reports").mkdir(exist_ok=True)
    (repo / "reports" / f"RV-{tid}.md").write_text("review report\n")
    git(repo, "add", f"reports/RV-{tid}.md")
    git(repo, "commit", "-qm", f"review {tid}")
    git(repo, "checkout", "-q", "main")
    ready(root, tid)


def test_ready_branches_with_reviews_stack_into_one_test(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    _reviewed_branch(root, repo, "aa", "a.txt")
    _reviewed_branch(root, repo, "bb", "b.txt")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests=f"echo run >> {runs}"), now=time.time())
    assert "lane/aa-swarm: merged" in out and "lane/bb-swarm: merged" in out, out
    assert len(runs.read_text().splitlines()) == 1, "both READY branches share one stack test"


def test_past_the_budget_one_untested_branch_is_tested_and_the_other_repo_waits(swarm_stack, tmp_path):
    """Past the pass budget only one repo's untested branch is tested: the next repo waits with the budget reason, it does not run a test."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    runs = tmp_path / "runs"
    repos = [mkrepo(tmp_path / n) for n in ("aa-one", "bb-two")]
    cfg = land_cfg(repos[0], tests=f"echo run >> {runs}")
    cfg["auto"].append(str(repos[1]))
    cfg["tests"][repos[1].name] = f"echo run >> {runs}"
    for repo in repos:
        tid = f"untested-{repo.name}"
        make_branch(repo, tid, [("u.txt", tid + "\n")])
        add_worktree(root, repo, tid)
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")
    out = str(merge_train.run_tick(root=root, cfg={**cfg, "pass_budget_s": 0}, now=time.time()))
    assert len(runs.read_text().splitlines()) == 1, out
    assert out.count("waiting (pass budget reached") == 1, out


@pytest.mark.parametrize("clean_first", [False, True])
def test_conflicting_branches_at_the_front_do_not_block_the_stack(swarm_stack, tmp_path, clean_first):
    """A stack keeps scanning past branches that conflict with main so clean READY branches still share one test."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    if clean_first:
        make_branch(repo, "a0", [("a0.txt", "a0\n")])
        add_worktree(root, repo, "a0")
        ready(root, "a0")
    for tid, text in (("aa", "aa\n"), ("ab", "ab\n")):
        make_branch(repo, tid, [("shared.txt", text)])
        add_worktree(root, repo, tid)
        ready(root, tid)
    (repo / "shared.txt").write_text("main\n")
    git(repo, "add", "shared.txt")
    git(repo, "commit", "-qm", "main moves shared.txt")
    for tid in (("bb",) if clean_first else ("ba", "bb")):
        make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
        add_worktree(root, repo, tid)
        ready(root, tid)
    cfg = {**land_cfg(repo, tests=f"echo run >> {runs}"), "per_tick": 2}
    if clean_first: cfg["pass_budget_s"] = 0
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    first = "a0" if clean_first else "ba"
    assert f"lane/{first}-swarm: merged" in out and "lane/bb-swarm: merged" in out, out
    assert len(runs.read_text().splitlines()) == 1, "clean branches behind conflicting ones share one stack test"
    assert "lane/aa-swarm: conflict -> resolving res-aa" in out, out
    assert (root / "queue" / "res-aa.md").exists()


def test_a_stack_conflict_that_applies_to_main_gets_no_extra_test_slot(swarm_stack, tmp_path):
    """aa is tested but cannot merge, so ab, which only conflicted with aa in the stack, applies to main: with both slots used it waits."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    (repo / "shared.txt").write_text("base\n")
    git(repo, "add", "shared.txt")
    git(repo, "commit", "-qm", "base")
    for tid, name in (("aa", "shared.txt"), ("ab", "shared.txt"), ("ac", "ac.txt")):
        make_branch(repo, tid, [(name, tid + "\n")])
        add_worktree(root, repo, tid)
        ready(root, tid)
    (repo / "shared.txt").write_text("unsaved\n")
    out = merge_train.run_tick(root=root, cfg={**land_cfg(repo), "per_tick": 2}, now=time.time())
    assert "lane/ab-swarm: waiting (no test slot left this pass)" in out, out


def test_a_fast_repo_does_not_wait_behind_a_slow_one_when_the_budget_is_spent(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    slow, fast = mkrepo(tmp_path / "a-slow"), mkrepo(tmp_path / "z-fast")
    runs = tmp_path / "runs"
    cfg = land_cfg(slow, tests=f"echo slow >> {runs}")
    cfg["auto"].append(str(fast))
    cfg["tests"][fast.name] = f"echo fast >> {runs}"
    for repo, tid in ((slow, "slow"), (fast, "fast")):
        make_branch(repo, tid, [("f.txt", tid + "\n")])
        add_worktree(root, repo, tid)
        ready(root, tid)
    out = merge_train.run_tick(root=root, cfg={**cfg, "pass_budget_s": 0}, now=time.time())
    assert "lane/slow-swarm: merged" in out and "lane/fast-swarm: merged" in out, out
    assert "slow" in runs.read_text() and "fast" in runs.read_text(), runs.read_text()


def test_fifteen_ready_branches_merge_in_one_pass_at_the_default_per_tick(swarm_stack, tmp_path):
    """The default per-repo slot count serves a hand-batch-sized stack: 15 READY branches merge in one pass."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    tids = [f"b{i:02d}" for i in range(15)]
    for tid in tids:
        make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
        add_worktree(root, repo, tid)
        ready(root, tid)
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests=f"echo run >> {runs}"), now=time.time())
    for tid in tids:
        assert f"lane/{tid}-swarm: merged" in out, out
    assert len(runs.read_text().splitlines()) <= 2, "the stack shares one suite run"


def test_never_tried_readiest_work_is_fewest_behind_main_first(swarm_stack, tmp_path):
    """Among never-tried READY branches the one fewest commits behind main is served first, so a slot is not spent on the oldest, far-behind branch."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    make_branch(repo, "far", [("far.txt", "far\n")])
    add_worktree(root, repo, "far")
    ready(root, "far")
    for i in range(5):
        (repo / f"fill{i}.txt").write_text(f"{i}\n")
        git(repo, "add", f"fill{i}.txt")
        git(repo, "commit", "-qm", f"fill {i}")
    make_branch(repo, "near", [("near.txt", "near\n")])
    add_worktree(root, repo, "near")
    ready(root, "near")
    cfg = {**land_cfg(repo, tests=f"echo run >> {runs}"), "per_tick": 1}
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert "lane/near-swarm: merged" in out, out
    assert "lane/far-swarm: merged" not in out, out


def _reviewed_code_branch(root, repo, tid, path):
    """A READY branch whose review changed code, not just a report."""
    make_branch(repo, tid, [(path, path + "\n")])
    add_worktree(root, repo, tid)
    git(repo, "checkout", "-q", "-b", f"lane/rv-{tid}-swarm", f"lane/{tid}-swarm")
    (repo / path).write_text(path + " fixed by review\n")
    git(repo, "add", path)
    git(repo, "commit", "-qm", f"review fix {tid}")
    git(repo, "checkout", "-q", "main")
    ready(root, tid)


def test_untested_branches_of_one_repo_share_one_stack_test(swarm_stack, tmp_path):
    """The unreviewed branches of one repo run the suite once, not once each, and each green member is recorded tested."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    for tid in ("ua", "ub"):
        make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
        add_worktree(root, repo, tid)
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests=f"echo run >> {runs}"), now=time.time())
    assert len(runs.read_text().splitlines()) == 1, out
    for tid in ("ua", "ub"):
        assert train_state(root, f"lane/{tid}-swarm")["state"] == "tested", out


def test_review_code_fixes_stack_into_one_test_instead_of_a_solo_run(swarm_stack, tmp_path):
    """A branch whose review changed code is merged with its fix commits into the stack, not skipped to its own run."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    runs = tmp_path / "runs"
    _reviewed_code_branch(root, repo, "aa", "a.txt")
    _reviewed_code_branch(root, repo, "bb", "b.txt")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests=f"echo run >> {runs}"), now=time.time())
    assert "lane/aa-swarm: merged" in out and "lane/bb-swarm: merged" in out, out
    assert len(runs.read_text().splitlines()) == 1, out
    assert (repo / "a.txt").read_text() == "a.txt fixed by review\n"


def test_a_red_untested_member_does_not_starve_the_green_one(swarm_stack, tmp_path):
    """Halving the untested stack finds the green member; the red one is still tested on its own and fails."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    for tid in ("ua", "ub"):
        make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
        add_worktree(root, repo, tid)
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo, tests="test ! -e ub.txt"), now=time.time())
    assert train_state(root, "lane/ua-swarm")["state"] == "tested", out
    assert train_state(root, "lane/ub-swarm")["state"] == "test-failed", out


def test_tested_reviewed_ready_work_merges_before_never_tried_work_without_a_retest(swarm_stack, tmp_path):
    """A READY branch tested green on this main with unchanged review branches is proven (no retest) and served before never-tried work."""
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo, runs = mkrepo(tmp_path / "repo"), tmp_path / "runs"
    _reviewed_code_branch(root, repo, "aa", "a.txt")
    cfg = land_cfg(repo, tests=f"echo run >> {runs}")
    base = git(repo, "rev-parse", "main").strip()
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert "lane/aa-swarm: merged" in out, out
    rec = dict(json.loads((root / "train.json").read_text())["branches"]["lane/aa-swarm"], state="tested")
    git(repo, "reset", "--hard", base)
    for name in ("landed.txt", "LANDED.tsv"):
        if (root / name).exists(): (root / name).write_text("")
    st = json.loads((root / "train.json").read_text())
    st["branches"]["lane/aa-swarm"] = rec
    (root / "train.json").write_text(json.dumps(st))
    add_worktree(root, repo, "aa")
    make_branch(repo, "zz", [("z.txt", "z\n")])
    add_worktree(root, repo, "zz")
    ready(root, "zz")
    runs.write_text("")
    out = merge_train.run_tick(root=root, cfg={**cfg, "per_tick": 1}, now=time.time() + 1)
    assert "lane/aa-swarm: merged" in out, out
    assert "lane/zz-swarm: merged" not in out, out
    assert runs.read_text().strip() == "", "the tested tree merges without another test run"
