"""ASKS 868 fix 1: the job prompt names the test files on the command line."""
from conftest import lane


def test_job_fixed_names_the_test_files_on_the_command_line(swarm_stack):
    st = swarm_stack({"free": lane()})
    t = st.load("run").job_fixed(False)
    assert "Run the narrowest test that proves your change, not the whole suite." in t
    assert "Name the test files on the command line (a bare pytest collects everything)." in t
    assert "Do what was asked in full. Add no hook, guard, gate, lint, block or safety check the brief does not ask for. Slimming cards, lessons, memory or transcripts deletes or keeps text and never turns it into a check. A reviewer reports an unasked added check as a finding." in t
    assert st.load("run").job_fixed(True)[: len(t)] == t   # the clause stays job-independent, so the shared cache prefix holds
