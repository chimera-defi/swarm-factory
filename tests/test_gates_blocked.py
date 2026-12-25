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
