"""Two different jobs in one repo share every fixed prompt line up front (prompt cache prefix)."""
from conftest import lane


def test_two_jobs_in_one_repo_share_longest_fixed_prefix(swarm_stack, tmp_path):
    model = "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"
    st = swarm_stack({"fireworks": lane(model=model)}, frames={"ab": 1})
    run = st.load("run")
    repo = str(tmp_path / "repo")
    ta = (repo, str(tmp_path / "wt-a"), "lane/job-a-1225-swarm", "base")
    tb = (repo, str(tmp_path / "wt-b"), "lane/job-b-1225-swarm", "base")
    ba = f"cwd: {repo}\nlane: fireworks\nTask a.\n"
    bb = f"cwd: {repo}\nlane: fireworks\nTask b.\n"
    L = run.pools.LANES["fireworks"]
    fa, _ = run.frames.wrap("job-a", ba, "build", "fireworks", L)
    fb, _ = run.frames.wrap("job-b", bb, "build", "fireworks", L)
    pa = run.job_prompt(fa, repo, ta, 3600, False, ba)
    pb = run.job_prompt(fb, repo, tb, 1800, False, bb)
    fixed = run.search_hygiene() + run.job_fixed(False)
    head = fa[:fa.index(ba)]
    shared = len(fixed) + len(head)
    assert pa[:shared] == pb[:shared] == fixed + head
    assert pa[shared:].splitlines()[2] != pb[shared:].splitlines()[2]
    assert len(fixed) > 400 and ta[1] not in pa[:shared] and tb[1] not in pb[:shared]
    assert "3600" not in pa[:shared] and "1800" not in pb[:shared]
