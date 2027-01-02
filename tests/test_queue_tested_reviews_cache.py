"""queue_tested_reviews scans the tested train rows only when train.json changes, not on every 15 s serve look."""
import json
import time

from conftest import git, lane, mkrepo, point_root


def test_an_unchanged_train_state_is_not_scanned_again(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"any": lane()})
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/x-swarm")
    (repo / "x.txt").write_text("x\n"); git(repo, "add", "x.txt"); git(repo, "commit", "-qm", "x")
    tip = git(repo, "rev-parse", "lane/x-swarm").strip()
    with open(st.root / "STATUS.tsv", "a") as fh:
        fh.write(f"{time.strftime('%H:%MZ', time.gmtime())}\tany\tx\tok\tcommits=1\n")
    (st.root / "train.json").write_text(json.dumps({"branches": {"lane/x-swarm": {
        "state": "tested", "repo": str(repo), "tid": "x", "src": tip}}}))
    scans, real = [], run.land_ready.train_branches
    def spy(root=None):
        scans.append(root)
        return real(root)
    monkeypatch.setattr(run.land_ready, "train_branches", spy)
    assert run.queue_tested_reviews() == 1
    assert len(scans) == 1, scans
    assert run.queue_tested_reviews() == 0
    assert len(scans) == 1, "unchanged train.json must not be rescanned"
    (st.root / "train.json").write_text(json.dumps({"branches": {"lane/x-swarm": {
        "state": "tested", "repo": str(repo), "tid": "x", "src": tip, "note": "changed"}}}))
    assert run.queue_tested_reviews() == 0
    assert len(scans) == 2, "a changed train.json is scanned again"
