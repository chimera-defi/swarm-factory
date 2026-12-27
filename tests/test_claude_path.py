"""The claude lane's permission flags can be set by the install, and a brief whose output is none is told what to do."""
from types import SimpleNamespace

from swarm.adapters.claude import Claude
from swarm.core import brief


def test_permission_flags_can_be_set_by_the_install(monkeypatch):
    job = SimpleNamespace(bin="claude", model="small", prompt="do it")
    monkeypatch.delenv("SWARM_CLAUDE_ARGS", raising=False)
    assert Claude().command(job) == ["claude", "-p", "--model", "small", "--dangerously-skip-permissions", "do it"]
    monkeypatch.setenv("SWARM_CLAUDE_ARGS", "--permission-mode acceptEdits")
    assert Claude().command(job) == ["claude", "-p", "--model", "small", "--permission-mode", "acceptEdits", "do it"]


def test_output_none_says_to_leave_the_line_out():
    text = "cwd: /tmp\nlane: any\noutput: {}\nReview the branch and print a verdict.\n"
    said = lambda out: " ".join(brief.problems(text.format(out), check_cwd=False))
    assert "leave the line out" in said("none")
    assert "reports/summary.md" in said("summary")
