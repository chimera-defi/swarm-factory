# merged from test_blocked_verdict_1227.py
"""fx-902: a job whose own report verdict is a line starting BLOCKED:/blocked: is blocked, not ok; a mention stays ok."""
import pathlib, sys, types

import pytest

from conftest import lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _keep_the_runner():
    import swarm.core.gates as gates
    was = gates._run, gates.RULINGS
    yield
    gates._run, gates.RULINGS = was


def _wired(names):
    import swarm.core.gates as gates
    gates.configure(types.SimpleNamespace(git=lambda cwd, cmd, *a: names if cmd == "diff" else "", routing=types.SimpleNamespace(RULINGS=None)))
    return gates


def test_report_verdict_blocked_is_not_ok(tmp_path):
    (tmp_path / "reports").mkdir(); (tmp_path / "reports" / "j.md").write_text("Summary.\nblocked: eval harness busy\n")
    gates = _wired("reports/j.md\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("Done, report written.\n", tree, "HEAD")
    assert out[0] == "all" and "blocked: eval harness busy" in out[1], out


def test_final_answer_verdict_line_blocked_is_not_ok(tmp_path):
    (tmp_path / "report.md").write_text("ok\n")
    gates = _wired("report.md\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("Report written.\nBLOCKED: eval harness busy\n", tree, "HEAD")
    assert out[0] == "all" and "BLOCKED: eval harness busy" in out[1], out


def test_report_mentioning_blocked_stays_ok(tmp_path):
    (tmp_path / "report.md").write_text("The previous run was blocked by the harness; this one finished.\n")
    gates = _wired("report.md\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("Done, report written.\n", tree, "HEAD") == ("", "")


def test_blocked_report_verdict_retries_not_ok(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "printf 'Summary.\\nblocked: eval harness busy\\n' > report.md\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm report\necho Done.\nexit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "blind", repo, "Sweep the branches and write REPORT.md.\n", extra="output: report.md\nreview: none\n")

    worker_once(run, root, "laneA")
    from swarm.core import history as sr
    assert "ok" not in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) != "ok"
    assert (root / "queue" / "blind-retry.md").exists(), "a blocked report gets one retry, not ok"


@pytest.mark.parametrize("prefix", ["- ", "## "])
def test_blocked_statistic_is_not_a_verdict(tmp_path, prefix):
    line = prefix + "Blocked: 2 SSRF requests rejected; work completed."
    gates = _wired("report.md\n")
    assert gates.blocked_report(line, (None, tmp_path), "HEAD") == ("", "")
    (tmp_path / "report.md").write_text("Summary.\n" + line)
    assert gates.blocked_report("Done.", (None, tmp_path), "HEAD") == ("", "")


def test_untracked_report_verdict_is_not_ok(tmp_path):
    from conftest import git
    repo = mkrepo(tmp_path / "repo")
    (repo / "reports").mkdir()
    (repo / "reports" / "job.md").write_text("Summary.\nBlocked: harness busy\n")
    gates = _wired("")
    gates._run.git = git
    assert gates.blocked_report("Done.", (None, repo), "HEAD") == ("all", "Blocked: harness busy")


def test_untracked_code_prevents_report_only_reset(tmp_path):
    from conftest import git
    repo = mkrepo(tmp_path / "repo")
    (repo / "work.py").write_text("value = 1\n")
    gates = _wired("")
    gates._run.git = git
    assert gates.blocked_report("Blocked: harness busy", (None, repo), "HEAD")[0] == "part"
