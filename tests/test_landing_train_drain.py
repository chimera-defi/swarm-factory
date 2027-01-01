"""Land train backlog: branches that need no test are handled past the pass budget, and repos test side by side."""
import json
import threading
import time

from conftest import git, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready


def _finished(root, repo, tid, path, text):
    make_branch(repo, tid, [(path, text)])
    add_worktree(root, repo, tid)
    with open(root / "STATUS.tsv", "a") as fh: fh.write(f"t\tlane\t{tid}\tok\n")


def test_past_the_budget_a_conflict_is_still_handled_and_clean_branches_share_a_stack(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo, runs = mkrepo(tmp_path / "repo"), tmp_path / "runs"
    for tid, path in (("aa", "a.txt"), ("bb", "b.txt"), ("cc", "shared.txt")):
        _finished(root, repo, tid, path, tid + "\n")
    (repo / "shared.txt").write_text("main\n")
    git(repo, "add", "shared.txt")
    git(repo, "commit", "-qm", "main moves shared.txt")
    out = str(merge_train.run_tick(root=root, cfg={**land_cfg(repo, tests=f"echo run >> {runs}"), "pass_budget_s": 0}, now=time.time()))
    assert len(runs.read_text().splitlines()) == 1, out
    assert "lane/cc-swarm: conflict -> resolving res-cc" in out, out
    assert "lane/aa-swarm: tested (stack)" in out and "lane/bb-swarm: tested (stack)" in out, out
    rows = json.loads((root / "train.json").read_text())["branches"]
    assert all(rows[f"lane/{t}-swarm"]["state"] == "tested" for t in ("aa", "bb")), "the clean branches share the one stack test"


def test_the_drain_leaves_a_repo_its_turn_and_its_waiting_rows_unchanged(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repos = [mkrepo(tmp_path / n) for n in ("aa-one", "bb-two")]
    cfg = land_cfg(repos[0])
    cfg["auto"].append(str(repos[1]))
    for repo in repos: _finished(root, repo, "u-" + repo.name, "u.txt", "u\n")
    old = {"state": "tested", "src": "old", "tested": "old", "repo": str(repos[1])}
    (root / "train.json").write_text(json.dumps({"branches": {"lane/u-bb-two-swarm": old}}))
    merge_train.run_tick(root=root, cfg={**cfg, "pass_budget_s": 0}, now=time.time())
    st = json.loads((root / "train.json").read_text())
    assert str(repos[1]) not in st["repo_pass"], st["repo_pass"]
    assert st["branches"]["lane/u-bb-two-swarm"] == old, st["branches"]


def test_two_repos_test_at_the_same_time(swarm_stack, tmp_path, monkeypatch):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repos = [mkrepo(tmp_path / n) for n in ("one", "two")]
    both = threading.Barrier(2, timeout=10)   # breaks unless the other repo's test is running too
    monkeypatch.setattr(merge_train, "_run_tests", lambda cmd, wt, cap=None: (both.wait(), (True, "ok"))[1])
    cfg = {**land_cfg(repos[0]), "parallel_tests": 2}
    cfg["auto"].append(str(repos[1]))
    for repo in repos: _finished(root, repo, "u-" + repo.name, "u.txt", "u\n")
    out = str(merge_train.run_tick(root=root, cfg=cfg, now=time.time()))
    assert out.count("tested, awaiting review") == 2, out


def test_approved_work_of_two_repos_tests_at_the_same_time(swarm_stack, tmp_path, monkeypatch):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repos = [mkrepo(tmp_path / n) for n in ("one", "two")]
    both = threading.Barrier(2, timeout=10)
    monkeypatch.setattr(merge_train, "_run_tests", lambda cmd, wt, cap=None: (both.wait(), (True, "ok"))[1])
    cfg = {**land_cfg(repos[0]), "parallel_tests": 2}
    cfg["auto"].append(str(repos[1]))
    for repo in repos:
        _finished(root, repo, "u-" + repo.name, "u.txt", "u\n")
        ready(root, "u-" + repo.name)
    out = str(merge_train.run_tick(root=root, cfg=cfg, now=time.time()))
    assert out.count("merged ") == 2, out
