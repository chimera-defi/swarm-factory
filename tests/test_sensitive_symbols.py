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
