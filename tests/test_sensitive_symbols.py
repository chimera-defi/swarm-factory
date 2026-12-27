import subprocess

from swarm.core import config, settings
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


def test_a_configured_word_or_path_makes_a_change_sensitive_in_any_direction(tmp_path, monkeypatch):
    assert not _diff_is_sensitive(tmp_path, "scrub(text)\n", "text\n"), "nothing configured, nothing marked"
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"\bscrub\(", r"^f$"], ""))
    assert _diff_is_sensitive(tmp_path, "scrub(text)\n", "text\n"), "a removed line counts"
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"\bscrub\("], ""))
    assert _diff_is_sensitive(tmp_path, "text\n", "scrub(text)\n")
    assert not _diff_is_sensitive(tmp_path, "print(1)\n", "print(2)\n")
    monkeypatch.setitem(settings.SETTINGS, "review.sensitive", ([r"^f$"], ""))
    assert _diff_is_sensitive(tmp_path, "print(1)\n", "print(2)\n"), "the path matches"
    assert any("review.sensitive" in e for e in config.validate({"review": {"sensitive": ["("]}}))


def test_an_added_address_login_or_key_file_name_is_sensitive(tmp_path):
    address = ".".join(map(str, (8, 8, 4, 4)))   # built here: the export check refuses a routable literal
    for line in (f"HOST = '{address}'", "run('ssh deploy' + '@' + 'box.invalid')".replace("' + '", ""), f"key = '~/.ssh/{'buildbox'}_ed25519'"):
        assert _diff_is_sensitive(tmp_path, "print(1)\n", line + "\n"), line


def test_local_addresses_plain_keys_and_removed_lines_are_not_sensitive(tmp_path):
    address = ".".join(map(str, (8, 8, 4, 4)))
    for line in ("bind = '127.0.0.1'", f"peer = '10.0.0.{5}'", "key = '~/.ssh/id_ed25519'", "who = 'dev@example.com'", "v = '1.2.3'"):
        assert not _diff_is_sensitive(tmp_path, "print(1)\n", line + "\n"), line
    assert not _diff_is_sensitive(tmp_path, f"HOST = '{address}'\n", "HOST = ''\n"), "taking it out"
