"""Approved work merges without waiting on untested work, and a tree already tested green is not tested again."""
import time

from conftest import mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready


def test_tested_approved_branch_merges_before_untested_and_without_a_retest(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    runs = tmp_path / "runs"
    first, second = mkrepo(tmp_path / "first"), mkrepo(tmp_path / "second")
    cfg = land_cfg(first, tests=f"ls >> {runs} && echo end >> {runs}")
    cfg["auto"].append(str(second))
    cfg["tests"][second.name] = cfg["tests"][first.name]
    def built(tid):
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")
    make_branch(second, "done", [("done.py", "x\n")])
    add_worktree(root, second, "done")
    built("done")
    assert "lane/done-swarm: tested, awaiting review" in merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    make_branch(first, "new", [("new.py", "x\n")])
    add_worktree(root, first, "new")
    built("new")
    ready(root, "done", "land")
    before = runs.read_text().count("end")
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time() + 1)
    assert out.index("lane/done-swarm: merged") < out.index("lane/new-swarm: tested"), out
    assert runs.read_text().count("end") == before + 1, "only the untested branch ran its test"


def test_proven_branches_keep_to_the_pass_budget(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repos = [mkrepo(tmp_path / n) for n in ("one", "two")]
    cfg = land_cfg(repos[0], tests="true")
    cfg["auto"].append(str(repos[1]))
    cfg["tests"][repos[1].name] = "true"
    for repo in repos:
        tid = f"done-{repo.name}"
        make_branch(repo, tid, [("done.py", "x\n")])
        add_worktree(root, repo, tid)
        with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")
    assert str(merge_train.run_tick(root=root, cfg=cfg, now=time.time())).count("tested, awaiting review") == 2
    for repo in repos: ready(root, f"done-{repo.name}", "land")
    out = str(merge_train.run_tick(root=root, cfg=dict(cfg, pass_budget_s=0), now=time.time() + 1))
    assert out.count(": merged") == 1, out


def test_train_own_repo_first_and_missed_passes_age_ahead(tmp_path, monkeypatch):
    import os
    from swarm.core.landing import train as M

    own, other = tmp_path / "swarm", tmp_path / "other"
    monkeypatch.setattr(M, "ROOT", own)
    items = [("lane/a-swarm", "a", "swarm", True)]
    auto = {os.path.realpath(other)}
    key = lambda repo, pass_no=2, rpass=None, served=None: M._repo_key(
        os.path.realpath(repo), items, pass_no, rpass or {}, served or {}, auto)
    assert key(own) < key(other), (key(own), key(other))
    assert key(other, pass_no=3, rpass={os.path.realpath(other): 1}) < key(
        own, pass_no=3, rpass={os.path.realpath(own): 2}), "a repo that missed passes still ages ahead"
