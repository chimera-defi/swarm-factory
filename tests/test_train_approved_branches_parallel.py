"""Approved branches of one repo test on their own trees side by side on a red stack, then merge in order, and a pass logs its phases."""
import pathlib
import threading
import time

from conftest import mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state


def test_red_approved_stack_tests_branches_side_by_side_and_merges_green_in_order(swarm_stack, tmp_path, monkeypatch):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    for tid in ("aa", "ab", "ac"):
        make_branch(repo, tid, [(tid + ".txt", tid + "\n"), (("bad.txt", "bad\n") if tid == "ac" else ("ok-" + tid + ".txt", tid + "\n"))])
        add_worktree(root, repo, tid)
        ready(root, tid)
    lock, active, peak = threading.Lock(), [0], [0]
    free = threading.Event()
    def fake(cmd, wt, cap=None):
        if "probe-" in str(wt):
            with lock:
                active[0] += 1; peak[0] = max(peak[0], active[0])
                if active[0] >= 2: free.set()
            free.wait(5)
            with lock: active[0] -= 1
        ok = not list(pathlib.Path(wt).glob("bad.txt"))
        return ok, ("" if ok else "FAILED tests/test_bad.py::test_bad")
    monkeypatch.setattr(merge_train, "_run_tests", fake)
    cfg = {**land_cfg(repo), "parallel_tests": 4}
    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())
    assert peak[0] >= 2, f"approved branches of one repo did not run side by side: {out}"
    assert "lane/aa-swarm: merged" in out and "lane/ab-swarm: merged" in out, out
    assert out.index("lane/aa-swarm: merged") < out.index("lane/ab-swarm: merged"), out
    assert "lane/ac-swarm: blocked test" in out and train_state(root, "lane/ac-swarm")["state"] == "test-failed", out
    assert not (repo / "bad.txt").exists() and (repo / "aa.txt").exists() and (repo / "ab.txt").exists()


def test_each_pass_logs_its_phase_timings_to_ops_loop_log(swarm_stack, tmp_path):
    root = swarm_stack({}).root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "aa", [("a.txt", "a\n")])
    add_worktree(root, repo, "aa")
    ready(root, "aa")
    merge_train.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    lines = [l for l in (root / "OPS_LOOP.log").read_text().splitlines() if "\ttrain\tphases " in l]
    assert len(lines) == 1, lines
    line = lines[0]
    for phase in ("refresh=", "gather=", "order=", "proven=", "approved=", "untested=", "drain=", "finish=", "total="):
        assert phase in line, line
