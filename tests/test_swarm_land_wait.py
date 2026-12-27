"""swarm-land waits out a busy merge train instead of failing for a manual retry."""
import fcntl, json, os

from conftest import git, lane, mkrepo
from fixtures_land import add_worktree, make_branch, ready, swarm_land


def test_swarm_land_waits_for_a_busy_train(swarm_stack, tmp_path):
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
