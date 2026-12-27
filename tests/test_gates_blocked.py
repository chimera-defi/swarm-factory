"""blocked_report: a box run blocked on host data never half-passes when the data is absent."""
import pathlib, sys, types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _keep_the_runner():
    """_wired() injects a stub runner; later test files need the real one back."""
    import swarm.core.gates as gates
    was = gates._run, gates.RULINGS
    yield
    gates._run, gates.RULINGS = was


def _wired(git_names):
    import swarm.core.gates as gates
    run = types.SimpleNamespace(git=lambda cwd, *a: git_names, routing=types.SimpleNamespace(RULINGS=None))
    gates.configure(run)
    return gates


def test_final_blocked_with_code_commits_is_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("BLOCKED: NO HOST DATA\n", tree, "HEAD")
    assert out[0] in ("all", "part") and out[1], out


def test_missing_path_this_host_has_is_part(tmp_path):
    p = tmp_path / "hostdata"; p.write_text("x")
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = f"BLOCKED: missing {p} not mounted"
    out = gates.blocked_report(line + "\nDone.\n", tree, "HEAD")
    assert out == ("part", line), out


def test_missing_path_absent_even_on_host_is_all(tmp_path):
    gone = tmp_path / "gone"; assert not gone.exists()
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = f"BLOCKED: {gone} does not exist"
    out = gates.blocked_report(line + "\n", tree, "HEAD")
    assert out[0] == "all" and gone.name in out[1], out


def test_mid_report_missing_path_absent_resets_and_present_is_part(tmp_path):
    gone = tmp_path / "gone"; assert not gone.exists()
    have = tmp_path / "have"; have.write_text("x")
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report(f"Done.\nBLOCKED: missing {gone} does not exist\n", tree, "HEAD")[0] == "all"
    assert gates.blocked_report(f"Done.\nBLOCKED: missing {have} not mounted\n", tree, "HEAD")[0] == "part"


def test_md_only_blocked_final_is_all(tmp_path):
    gates = _wired("report.md\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("BLOCKED: NO HOST DATA\n", tree, "HEAD")
    assert out[0] == "all", out


def test_clean_run_is_not_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("Done, all good.\n", tree, "HEAD") == ("", "")


def test_blocked_none_is_not_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("BLOCKED: none\n", tree, "HEAD") == ("", "")


@pytest.mark.parametrize("names,answer", [
    ("feature.py", "Committed. Tests pass.\n- Blocked requests with a missing header now return 403."),
    ("feature.py", "**Blocked users** absent from the list are handled."),
    ("DOMAINS.md", "Blocked-domain list is now documented in DOMAINS.md; committed."),
    ("DOMAINS.md", "Blocked jobs: 3 of 40 this week, table committed in DOMAINS.md."),
    ("feature.py", "BLOCKED rows no longer hide missing briefs. Fixed, tests pass."),
])
def test_blocked_prose_is_not_a_verdict(tmp_path, names, answer):
    assert _wired(names).blocked_report(answer, (None, tmp_path), "HEAD") == ("", "")


def test_missing_linter_side_note_keeps_build(tmp_path):
    answer = "Built and committed.\nBLOCKED: ruff not found on this box, lint skipped."
    assert _wired("feature.py").blocked_report(answer, (None, tmp_path), "HEAD") == ("", "")


def test_unknown_diff_cannot_authorize_reset(tmp_path):
    assert _wired(None).blocked_report("Blocked: missing input", (None, tmp_path), "HEAD")[0] == "part"


def test_rename_to_report_keeps_source_change(tmp_path):
    from conftest import git, mkrepo
    (tmp_path / "source.py").write_text("value = 1\n")
    repo = mkrepo(tmp_path)
    git(repo, "mv", "source.py", "report.md")
    git(repo, "commit", "-qm", "rename")
    gates = _wired("")
    gates._run.git = git
    assert gates.blocked_report("Blocked: missing input", (None, repo), "HEAD^")[0] == "part"
