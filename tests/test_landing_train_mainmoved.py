"""When main advances while the train is testing, the branch is rebuilt on the new main and tested again in the same pass.

12-26: a repo merged every ~9 minutes while its suite ran 7-14 minutes, so branches sat `main-moved` and their test run was wasted.
"""
import time

from conftest import git
from fixtures_land import land_cfg, train_state
from test_landing_train import _branch, _move_main, _train


def _move_during(monkeypatch, repo, calls, every=False):
    from swarm.core.landing import train

    def run_tests(cmd, wt, cap=None):
        calls.append(cmd)
        if every or len(calls) == 1:
            _move_main(repo, f"moved{len(calls)}.txt", "moved\n")   # main advances while the branch is being tested
        return True, ""

    monkeypatch.setattr(train, "_run_tests", run_tests)


def test_main_moving_during_the_test_rebuilds_and_retests_in_the_same_pass(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    calls = []
    _move_during(monkeypatch, repo, calls)
    _branch(root, repo, "mv", [("mv.txt", "x\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/mv-swarm")["state"] == "merged", out
    assert len(calls) == 2, f"rebuilt on the new main and tested again: {calls}"
    assert (repo / "mv.txt").read_text() == "x\n" and (repo / "moved1.txt").read_text() == "moved\n"


def test_main_moving_twice_is_bounded_to_one_retry(swarm_stack, tmp_path, monkeypatch):
    M, root, repo = _train(swarm_stack, tmp_path)
    calls = []
    _move_during(monkeypatch, repo, calls, every=True)
    _branch(root, repo, "tw", [("tw.txt", "x\n")])
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/tw-swarm")["state"] == "main-moved", out
    assert len(calls) == 2, f"one retry only: {calls}"
    assert not (repo / "tw.txt").exists()


def test_a_main_moved_branch_is_served_before_an_untried_one_at_budget(swarm_stack, tmp_path, monkeypatch):
    """A branch the last pass could not merge because main moved is retested and merged before new, untried work."""
    M, root, repo = _train(swarm_stack, tmp_path)
    calls = []
    _move_during(monkeypatch, repo, calls, every=True)   # every test moves main: the pass ends main-moved
    _branch(root, repo, "mv", [("mv.txt", "x\n")])
    M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, "lane/mv-swarm")["state"] == "main-moved"
    calls.clear()
    from swarm.core.landing import train
    monkeypatch.setattr(train, "_run_tests", lambda cmd, wt, cap=None: (calls.append(cmd), (True, ""))[1])   # main holds still now
    _branch(root, repo, "un", [("un.txt", "y\n")])
    out = M.run_tick(root=root, cfg={**land_cfg(repo), "per_tick": 1}, now=time.time() + 1)
    assert train_state(root, "lane/mv-swarm")["state"] == "merged", out
    assert "lane/mv-swarm: merged" in out, out
    assert "lane/un-swarm: merged" not in out, out   # the main-moved branch takes the slot; the untried one waits
