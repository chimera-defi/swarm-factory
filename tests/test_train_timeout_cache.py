"""A box test-timeout is cached like a failed test: same main/branch/review waits out TIMEOUT_TTL instead of burning every pass."""
import time
from types import SimpleNamespace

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
    monkeypatch.setattr(T, "_run_tests", lambda cmd, wt, cap=None: (calls.append(1), (None, "box test no progress for 1200 s (not tested)"))[1])
    t0 = time.time()
    M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 3600}, now=t0)   # a budget that does not bind: a real box timeout is cached
    assert train_state(root, "lane/to-swarm")["state"] == "test-timeout" and len(calls) == 1
    M.run_tick(root=root, cfg=land_cfg(repo), now=t0 + 60)
    assert train_state(root, "lane/to-swarm")["state"] == "test-timeout" and len(calls) == 1, "cached timeout retried too soon"
    M.run_tick(root=root, cfg=land_cfg(repo), now=t0 + T.TIMEOUT_TTL + 1)
    assert len(calls) == 2, "timeout retried after TIMEOUT_TTL"


def test_the_pass_budget_cuts_a_test_wait_and_defers_the_branch(swarm_stack, tmp_path, monkeypatch, configure):
    configure({"landing.test_timeout_s": 1500})
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    root, repo = st.root, mkrepo(tmp_path / "repo")
    make_branch(repo, "to", [("a.txt", "changed\n")])
    add_worktree(root, repo, "to")
    ready(root, "to")
    caps = []
    monkeypatch.setattr(M, "_run_tests", lambda cmd, wt, cap=None: (caps.append(cap), (None, "timeout 300 s"))[1])
    monkeypatch.setattr(M.time, "monotonic", lambda: 1000.0)   # fake clock: the pass budget is exactly pass_budget_s
    M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 300}, now=time.time())
    assert caps == [300], "test wait not bounded by the 300 s pass budget left"
    assert train_state(root, "lane/to-swarm").get("state") != "test-timeout", "a budget-cut wait must not cache a test timeout"
    out = M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 20}, now=time.time())
    assert caps == [300, None] and "under 60 s" in out, "a budget under MIN_TEST_S keeps the setting and says so"


def test_the_budget_left_bounds_a_test_wait_only_when_it_binds(swarm_stack, monkeypatch, configure):
    configure({"landing.test_timeout_s": 1500})
    from swarm.core.landing import train as M
    obj = M.Pass.__new__(M.Pass)
    b = SimpleNamespace(name="to", branch="lane/to-swarm")
    monkeypatch.setattr(M.time, "monotonic", lambda: 1000.0)
    obj.say = lambda *a, **k: None
    obj.deadline = 1000.0 + 300
    assert obj._test_cap(b) == 300
    obj.deadline = 1000.0 + 1600
    assert obj._test_cap(b) is None, "a budget that is not the binding limit keeps the setting"
    del obj.deadline
    assert obj._test_cap(b) is None, "no budget: the setting applies, as before"


def test_a_stack_test_wait_is_bounded_by_the_pass_budget(swarm_stack, tmp_path, monkeypatch, configure):
    configure({"landing.test_timeout_s": 1500})
    st = swarm_stack({"plain": lane()})
    from swarm.core.landing import train as M
    point_root(st.root, M)
    root, repo = st.root, mkrepo(tmp_path / "repo")
    for tid in ("aa", "ab"):
        make_branch(repo, tid, [(tid + ".txt", tid + "\n")])
        add_worktree(root, repo, tid)
        ready(root, tid)
    caps = []
    monkeypatch.setattr(M, "_run_tests", lambda cmd, wt, cap=None: (caps.append(cap), (None, "timeout 300 s"))[1])
    monkeypatch.setattr(M.time, "monotonic", lambda: 1000.0)   # fake clock: the pass budget is exactly pass_budget_s
    out = M.run_tick(root=root, cfg={**land_cfg(repo), "pass_budget_s": 300}, now=time.time())
    assert caps and all(c == 300 for c in caps), f"stack test wait not bounded by the 300 s pass budget left: {caps}"
    for tid in ("aa", "ab"):
        row = train_state(root, f"lane/{tid}-swarm")
        assert row.get("state") not in ("test-failed", "test-timeout"), f"a budget-cut stack wait was cached: {row}"
    assert "pass budget: test cut at 300 s" in out, out
