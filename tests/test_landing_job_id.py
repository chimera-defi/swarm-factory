"""A job whose own id ends in -rN: landing looks up that job, not the name with the suffix stripped."""
import time

import pytest

from conftest import git, lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready, train_state


@pytest.mark.parametrize("job", ["x-r2", "x"])
def test_the_review_of_the_real_job_lands_a_continuation_of_a_rn_branch(swarm_stack, tmp_path, job):
    """Brief x-r2 alone: its review is rv-x-r2. With a brief x too, -r2 is a round of x and rv-x counts, as before."""
    root = swarm_stack({"plain": lane()}).root
    from swarm.core.landing import train as M
    point_root(root, M)
    repo = mkrepo(tmp_path / "repo")
    tid = "x-r2-cont-cont"
    branch = make_branch(repo, tid, [("f.txt", "x\n")])
    add_worktree(root, repo, tid)
    (root / "done").mkdir(exist_ok=True)
    for name in {job, "x-r2", "x-r2-cont", tid}:
        (root / "done" / f"{name}.md").write_text(f"cwd: {repo}\nlane: any\nwork\n")
    with open(root / "STATUS.tsv", "a") as status:
        status.write(f"{time.strftime('%H:%MZ', time.gmtime())}\tplain\t{tid}\tok\t-\n")
    ready(root, job)
    out = M.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert train_state(root, branch).get("state") == "merged", out
    assert git(repo, "show", "main:f.txt").strip() == "x"
