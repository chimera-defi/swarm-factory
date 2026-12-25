"""swarm-land waits out a busy merge train instead of failing for a manual retry."""
import fcntl, json, os, subprocess, sys, threading, time

from conftest import REPO, git, lane, mkrepo
from fixtures_land import add_worktree, make_branch, ready


def test_swarm_land_waits_for_a_busy_train(swarm_stack, tmp_path):
    from conftest import point_root
    import merge_train as M
    st = swarm_stack({"plain": lane()})
    point_root(st.root, M)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "x", [("b.txt", "feature\n")])
    add_worktree(st.root, repo, "x")
    ready(st.root, "x")

    def land(test):
        return subprocess.run([sys.executable, str(REPO / "swarm-land"), str(repo), "lane/x-swarm",
                               "--test", test, "--root", str(st.root)], capture_output=True, text=True, env=dict(os.environ))

    cfg = json.loads(open(os.environ["SWARM_ROUTING"]).read())
    cfg["landing"] = {"auto": [str(repo)], "tests": {"repo": "true"}}
    open(os.environ["SWARM_ROUTING"], "w").write(json.dumps(cfg))

    lock = st.root / ".train.lock"
    fh = open(lock, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    release = threading.Timer(3.0, lambda: fcntl.flock(fh, fcntl.LOCK_UN))
    release.start()
    try:
        ok = land("true")
    finally:
        release.cancel()
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert (repo / "b.txt").exists(), "the branch landed after the wait"
