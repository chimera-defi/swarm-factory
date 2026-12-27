"""RCA Rules 5 & 6: landing.hold entries (structured with expiry, plus legacy strings) and the
landed ledger accounting (landed_proof.landed_file / landed_set)."""
import pathlib
import time

from conftest import lane, mkrepo, point_root
from fixtures_land import LANE, add_worktree, land_cfg, make_branch, ready

LANE_DEF = lane(tool="opencode", model="test/plain", gateway="test", cap=1, privacy="any")


def _stack(swarm_stack, **kw):
    return swarm_stack({"plain": LANE_DEF}, **kw)


def test_structured_hold_blocks_while_active_and_logs(swarm_stack, tmp_path):
    """An active structured hold keeps the repo out of the train and names owner, reason and waiters (Rule 5)."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "held")
    make_branch(repo, "h1", [("h.txt", "held\n")])
    add_worktree(root, repo, "h1")
    ready(root, "h1", "land")
    cfg = {**land_cfg(repo), "hold": [{"repo": str(repo), "owner": "operator",
                                       "until": "2999-01-01T00:00Z", "why": "main red"}]}

    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())

    assert "held by operator" in out and "main red" in out, out
    assert "1 candidate" in out, out
    assert merge_train.git(str(repo), "rev-list", "--count", "main..lane/h1-swarm") != "0"
    assert not (repo / "h.txt").exists(), "a held repo is never merged"


def test_expired_structured_hold_lapses_and_train_proceeds(swarm_stack, tmp_path):
    """A structured hold whose until is in the past lapses on its own; the train merges as if it were never set (Rule 6)."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "expired")
    make_branch(repo, "e1", [("e.txt", "go\n")])
    add_worktree(root, repo, "e1")
    ready(root, "e1", "land")
    cfg = {**land_cfg(repo), "hold": [{"repo": str(repo), "owner": "operator",
                                       "until": "2000-01-01T00:00Z", "why": "stale"}]}

    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())

    assert ": merged " in out, out
    assert (repo / "e.txt").read_text() == "go\n", "an expired hold must not block the train"


def test_legacy_string_hold_still_blocks(swarm_stack, tmp_path):
    """A plain repo-name hold (the pre-Rule-6 shape) is still honoured."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "legacy")
    make_branch(repo, "l1", [("l.txt", "held\n")])
    add_worktree(root, repo, "l1")
    ready(root, "l1", "land")
    cfg = {**land_cfg(repo), "hold": [str(repo)]}

    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())

    assert "held by operator" in out, out
    assert not (repo / "l.txt").exists(), "a legacy string hold still blocks"


def test_branch_hold_blocks_only_that_branch_and_its_rv_branch(swarm_stack, tmp_path):
    """A hold entry with branch leaves the repo's other branches landing; its line names the held branch and why."""
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "branchheld")
    make_branch(repo, "held", [("held.txt", "held\n")])
    make_branch(repo, "free", [("free.txt", "free\n")])
    for tid in ("held", "free"):
        add_worktree(root, repo, tid)
        ready(root, tid, "land")
    cfg = {**land_cfg(repo), "hold": [{"repo": str(repo), "owner": "owner", "until": "2999-01-01T00:00Z",
                                       "why": "do not land", "branch": "lane/held-swarm"}]}

    out = merge_train.run_tick(root=root, cfg=cfg, now=time.time())

    assert "lane/held-swarm" in out and "held branch" in out and "do not land" in out, out
    assert not (repo / "held.txt").exists() and (repo / "free.txt").read_text() == "free\n", out
    assert merge_train.git(str(repo), "rev-list", "--count", "main..lane/held-swarm") != "0"


def test_branch_hold_matches_rv_and_leaves_repo_hold_unchanged():
    from swarm.core.landing import train as mt
    now = 1_000_000.0
    holds = mt._active_holds([{"repo": "/tmp/r", "owner": "o", "until": now + 10, "why": "w",
                               "branch": "lane/x-swarm"},
                              {"repo": "/tmp/other", "owner": "o", "until": now + 10, "why": "whole repo"}], now)
    assert set(holds) == {("/tmp/r", "lane/x-swarm"), "/tmp/other"}
    assert mt._hold_for(holds, "/tmp/r", "lane/x-swarm")["branch"] == "lane/x-swarm"
    assert mt._hold_for(holds, "/tmp/r", "lane/rv-x-swarm")["owner"] == "o"
    assert mt._hold_for(holds, "/tmp/r", "lane/other-swarm") is None
    assert mt._hold_for(holds, "/tmp/other", "lane/other-swarm")["why"] == "whole repo"


def test_landed_set_returns_landed_branch_names(tmp_path):
    """landed_proof.landed_set reads the one ledger path cleanly and treats a missing file as empty."""
    from swarm.core.landing import proof as lp
    root = tmp_path / "root"
    root.mkdir()
    lp.landed_file(root).write_text("lane/a-swarm\nlane/b-swarm\n")

    assert lp.landed_file(root) == pathlib.Path(root) / "landed.txt"
    assert lp.landed_set(root) == {"lane/a-swarm", "lane/b-swarm"}
    assert lp.landed_set(tmp_path / "missing") == set()


def test_active_holds_normalizes_shapes_and_expiry():
    """_active_holds takes a list, a single structured dict or a legacy {repo: why} mapping, and an epoch until."""
    from swarm.core.landing import train as mt
    now = 1_000_000.0

    assert set(mt._active_holds(["/tmp/legacy"], now)) == {"/tmp/legacy"}
    assert set(mt._active_holds({"/tmp/mapped": "main red"}, now)) == {"/tmp/mapped"}
    active = mt._active_holds({"repo": "/tmp/one", "owner": "op", "until": now + 10, "why": "w"}, now)
    assert active == {"/tmp/one": {"owner": "op", "why": "w", "until": now + 10}}
    assert mt._active_holds([{"repo": "/tmp/one", "owner": "op", "until": now - 10, "why": "w"}], now) == {}

