"""A job's final result names the commit, exact test command and what was not run (fb-2b6da8)."""
from conftest import lane


def test_job_tail_asks_for_commit_test_command_and_not_run(swarm_stack):
    st = swarm_stack({"free": lane()})
    tail = st.load("run").job_tail(3600).lower()
    assert "commit sha" in tail and "exact test command" in tail and "what you did not run" in tail
