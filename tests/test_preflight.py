"""Unit tests for the opt-in in-worker pre-flight verification module."""
import pathlib

from conftest import git, mkrepo

from swarm.core.preflight import PreflightFinding, format_repair_prompt, preflight_enabled, run_preflight


def _repo(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    return repo, git(repo, "rev-parse", "HEAD").strip()


def _commit(repo, edits, message="change"):
    for name, text in edits.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").strip()


def test_clean_diff_passes_all_checks(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/a.py": "def add(a, b):\n    return a + b\n", "README.md": "hello\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/a.py README.md\n" % repo)
    assert res.ok
    assert res.findings == []
    assert set(res.checks_run) == {"noop", "syntax", "secrets", "stray_reports", "paths"}
    assert res.elapsed_s >= 0
    assert format_repair_prompt(res) == ""


def test_unexpected_noop_flags_unless_expected(tmp_path):
    repo, base = _repo(tmp_path)
    brief = "cwd: %s\nlane: any\n" % repo
    res = run_preflight(repo, base, brief)
    assert not res.ok
    assert [f.check for f in res.findings] == ["noop"]
    ok = run_preflight(repo, base, brief, noop_expected=True)
    assert ok.ok
    assert ok.findings == []
    assert format_repair_prompt(res).startswith("Pre-flight verification failed")


def test_syntax_error_in_python_and_shell(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"bad.py": "def broken(:\n    pass\n", "bad.sh": "if true; then\n  echo hi\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    checks = [(f.check, f.path) for f in res.findings]
    assert ("syntax", "bad.py") in checks
    assert ("syntax", "bad.sh") in checks
    assert all(isinstance(f, PreflightFinding) for f in res.findings)


def test_leaked_secret_is_flagged_without_repeating_value(tmp_path):
    repo, base = _repo(tmp_path)
    value = "sk-" + "test1234567890"
    _commit(repo, {"secret.py": f"token = '{value}'\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    assert any(f.check == "secrets" and "secret.py:1" in f.message for f in res.findings)
    assert value not in " ".join(f.message for f in res.findings)
    prompt = format_repair_prompt(res)
    assert "secrets" in prompt and value not in prompt


def test_private_host_value_is_flagged_reusing_leaks(tmp_path):
    repo, base = _repo(tmp_path)
    host = ".".join(map(str, (8, 8, 4, 4)))
    _commit(repo, {"host.txt": f"server = {host}\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    assert any(f.check == "secrets" and "server address in host.txt:1" in f.message for f in res.findings)


def test_stray_report_artifacts_flagged_unless_requested(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"priv_reports/notes.md": "private\n", "fx-dump.md": "x\n", "REVIEW_extra.md": "y\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    stray = sorted(f.path for f in res.findings if f.check == "stray_reports")
    assert stray == ["REVIEW_extra.md", "fx-dump.md", "priv_reports/notes.md"]
    requested = run_preflight(repo, base, "cwd: %s\nlane: any\nWrite priv_reports/notes.md and fx-dump.md and REVIEW_extra.md\n" % repo)
    assert not any(f.check == "stray_reports" for f in requested.findings)


def test_out_of_scope_path_flagged_and_declared_test_allowed(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/a.py": "x = 1\n", "tests/test_a.py": "def test_a():\n    assert True\n", "other/b.py": "y = 2\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/a.py tests/test_a.py\n" % repo)
    assert not res.ok
    scope = [f for f in res.findings if f.check == "paths"]
    assert [f.path for f in scope] == ["other/b.py"]


def test_declared_paths_allow_directory_and_glob(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/pkg/mod.py": "x = 1\n", "tests/test_mod.py": "y = 2\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/ tests/test_*.py\n" % repo)
    assert res.ok
    assert not any(f.check == "paths" for f in res.findings)


def test_preflight_toggle_defaults_off(tmp_path):
    assert preflight_enabled({"verify": {"preflight": True}}) is True
    assert preflight_enabled({}) is False
    assert preflight_enabled({"verify": {"preflight": False}}) is False


def test_secret_in_uncommitted_or_untracked_file_is_flagged(tmp_path):
    repo, base = _repo(tmp_path)
    value = "sk-" + "test1234567890"
    (repo / "untracked.py").write_text(f"token = '{value}'\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    assert any(f.check == "secrets" and "untracked.py:1" in f.message for f in res.findings)
    _commit(repo, {"tracked.py": "x = 1\n"})
    value2 = "sk-" + "test0987654321"
    (repo / "tracked.py").write_text(f"token = '{value2}'\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert any(f.check == "secrets" and "tracked.py:1" in f.message for f in res.findings)


def test_gitignored_stray_reports_are_still_flagged(tmp_path):
    repo, _ = _repo(tmp_path)
    _commit(repo, {".gitignore": "priv_reports/\nfx-*.md\nREVIEW_*.md\n"})
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / "priv_reports").mkdir()
    (repo / "priv_reports" / "notes.md").write_text("private\n")
    (repo / "fx-dump.md").write_text("x\n")
    (repo / "REVIEW_extra.md").write_text("y\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    stray = sorted(f.path for f in res.findings if f.check == "stray_reports")
    assert stray == ["REVIEW_extra.md", "fx-dump.md", "priv_reports/notes.md"]


def test_negated_brief_mention_does_not_request_stray_report(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"priv_reports/old.md": "private\n", "src.py": "x = 1\n"})
    brief = "cwd: %s\nlane: any\nNever touch priv_reports/old.md; write src.py\n" % repo
    res = run_preflight(repo, base, brief)
    assert [f.path for f in res.findings if f.check == "stray_reports"] == ["priv_reports/old.md"]


def test_big_untracked_file_is_bounded(tmp_path):
    import time

    from swarm.core import preflight

    repo, base = _repo(tmp_path)
    big = repo / "big.bin"
    with open(big, "wb") as fh:
        fh.write((b"a" * 1023 + b"\n") * 4096)
        fh.seek(32 * 1024 * 1024)
        fh.write(b"tail\n")
    lines = preflight._untracked_lines(str(repo), 5)
    assert sum(len(text) for _, _, text in lines) <= preflight._MAX_UNTRACKED_CHARS + 1024
    assert len(lines) <= preflight._MAX_UNTRACKED_LINES + 1
    started = time.monotonic()
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    assert res.ok
    assert time.monotonic() - started < 5


def test_the_time_limit_reaches_the_diff_scan(tmp_path, monkeypatch):
    from swarm.core import preflight

    repo, base = _repo(tmp_path)
    seen = []
    monkeypatch.setattr(preflight.leaks, "worktree_lines", lambda wt, sha, timeout: seen.append(timeout) or [])
    run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True, timeout_s=7)
    assert len(seen) == 1 and 0 < seen[0] <= 7
