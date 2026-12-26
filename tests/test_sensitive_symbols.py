import subprocess

from swarm.core.reviews import sensitive_diff


def _diff_is_sensitive(tmp_path, before, after):
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()
    if not (tmp_path / ".git").exists(): git("init", "-q")
    shas = []
    for text in (before, after):
        (tmp_path / "f").write_text(text)
        git("add", "f")
        git("commit", "-qm", "c", "--allow-empty")
        shas.append(git("rev-parse", "HEAD"))
    return sensitive_diff(tmp_path, *shas)


def test_a_removed_line_that_starts_with_a_symbol_counts(tmp_path):
    assert _diff_is_sensitive(tmp_path, "scrub(text)\n", "text\n")


def test_a_telemetry_export_call_is_the_export_check(tmp_path):
    assert _diff_is_sensitive(tmp_path, "print(1)\n", "data = telemetry_export.export(hours=48, now=now)\n")


def test_a_scorecard_export_def_and_call_are_the_export_check(tmp_path):
    for line in ("def export(path, rows):", "export(T.ROOT / 'LANES.tsv', rows)", "writer = scorecard.export"):
        assert _diff_is_sensitive(tmp_path, "print(1)\n", line + "\n"), line


def test_the_cli_telemetry_export_action_is_the_export_check(tmp_path):
    for line in ('if getattr(a, "action", None) == "export":', 'if a.action=="export":',
                 '("action", {"choices": ("backfill", "export")})', "telemetry.export(hours=48)"):
        assert _diff_is_sensitive(tmp_path, "print(1)\n", line + "\n"), line


def test_a_shell_export_keyword_is_not_the_export_check(tmp_path):
    assert not _diff_is_sensitive(tmp_path, "print(1)\n", "cmd = 'export GIT_INDEX_FILE=/tmp/x.idx'\nexport PATH=$PATH\n")


def test_a_typescript_export_keyword_is_not_the_export_check(tmp_path):
    assert not _diff_is_sensitive(tmp_path, "print(1)\n", "export const foo = 1\nexport function f() {}\nexport default { a: 1 }\n")
