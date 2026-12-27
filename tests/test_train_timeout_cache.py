"""A box test-timeout is cached like a failed test: same main/branch/review waits out TIMEOUT_TTL instead of burning every pass."""
import time

from conftest import lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state


def test_box_test_timeout_is_cached_then_retried_after_ttl(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    root, repo = st.root, mkrepo(tmp_path / "repo")
    make_branch(repo, "to", [("a.txt", "changed\n")])
    add_worktree(root, repo, "to")
    ready(root, "to")
    calls = []
    from swarm.core.landing import train as T
    monkeypatch.setattr(T, "_run_tests", lambda cmd, wt: (calls.append(1), (None, "box test no progress for 1200 s (not tested)"))[1])
    t0 = time.time()
    M.run_tick(root=root, cfg=land_cfg(repo), now=t0)
    assert train_state(root, "lane/to-swarm")["state"] == "test-timeout" and len(calls) == 1
    M.run_tick(root=root, cfg=land_cfg(repo), now=t0 + 60)
    assert train_state(root, "lane/to-swarm")["state"] == "test-timeout" and len(calls) == 1, "cached timeout retried too soon"
    M.run_tick(root=root, cfg=land_cfg(repo), now=t0 + T.TIMEOUT_TTL + 1)
    assert len(calls) == 2, "timeout retried after TIMEOUT_TTL"
