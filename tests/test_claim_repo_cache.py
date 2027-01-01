"""A queued brief whose cwd is not a git repo costs one git call per pass, not one per look (pair-slowstarts-1227b)."""
from conftest import lane


def test_repo_path_asks_git_once_for_a_cwd_that_is_not_a_repo(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"free": lane(model="f/m", gateway="g", cap=1)})
    r = st.load("run")
    from swarm.core import claim
    monkeypatch.setattr(claim, "_REPO", {})
    calls, real = [], r.git
    monkeypatch.setattr(r, "git", lambda cwd, *a: (calls.append(a), real(cwd, *a))[1])
    monkeypatch.setattr(r._worker, "git", lambda cwd, *a: (calls.append(a), real(cwd, *a))[1])
    nongit = tmp_path / "refusals-work"
    nongit.mkdir()
    for _ in range(100):
        assert claim.repo_path(nongit, "--show-toplevel") is None
    assert len(calls) == 1, f"a pass over 100 looks at one non-repo cwd asked git {len(calls)} times"
