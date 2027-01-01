# merged from test_feedback_repair_landed_1229.py
"""a landed FEEDBACK row whose sha is not on main is re-pointed at its merge, else dropped."""
import subprocess

from swarm.addons import feedback


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


def _root(tmp_path):
    root = tmp_path / "root"
    for d in ("done", "taken", "queue", "out"):
        (root / d).mkdir(parents=True)
    (root / "STATUS.tsv").write_text("")
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("base\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _repo_with_landing(root, stem):
    repo = root.parent / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-q", "-b", f"lane/{stem}-swarm")
    (repo / "a.txt").write_text("fix\n")
    _git(repo, "commit", "-qam", "the fix")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", f"lane/{stem}-swarm", "-m", f"Merge lane/{stem}-swarm")
    (root / "done" / f"{stem}.md").write_text(f"cwd: {repo}\nlane: any\nwork\n")
    return repo


def _row(key, status="landed", brief="", sha="", reason=""):
    return [key, "2026-12-22T15:00Z", "me", "bug", status, brief, "2026-12-22T15:00Z", "1", "a note", reason, sha]


def test_a_landed_row_with_an_absent_sha_is_dropped_when_no_merge_names_it(tmp_path):
    root = _root(tmp_path)
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("ab12cd", sha="20b26d7a3e13c1aabc99760a9165dd5c8460251d")) + "\n")
    out = feedback.fb_repair_landed(root, apply=True)
    assert [(k, act) for k, act, _ in out] == [("ab12cd", "dropped")]
    row = feedback.read_rows(root)[0]
    assert row[4] == "dropped" and "not on main" in row[9]


def test_a_landed_row_is_repointed_at_the_merge_sha_of_its_brief(tmp_path):
    root = _root(tmp_path)
    stem = "bf-fbe062a5-12211915"
    repo = _repo_with_landing(root, stem)
    merge = _git(repo, "rev-parse", "HEAD")
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("e062a5", brief=stem, sha=stem)) + "\n")
    out = feedback.fb_repair_landed(root, apply=True)
    assert [(k, act) for k, act, _ in out] == [("e062a5", "repointed")]
    row = feedback.read_rows(root)[0]
    assert row[4] == "landed" and row[10] == merge
    assert feedback.fb_repair_landed(root, apply=True) == []


def test_a_landed_row_with_its_sha_in_the_brief_column_keeps_landed(tmp_path):
    root = _root(tmp_path)
    head = _git(root, "rev-parse", "HEAD")
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("3925de", brief=head)[:9]) + "\n")
    assert [(k, act) for k, act, _ in feedback.fb_repair_landed(root, apply=True)] == [("3925de", "repointed")]
    row = feedback.read_rows(root)[0]
    assert row[4] == "landed" and row[10] == head


def test_dry_run_reports_and_writes_nothing(tmp_path):
    root = _root(tmp_path)
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("cd34ef", sha="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")) + "\n")
    out = feedback.fb_repair_landed(root)
    assert [(k, act) for k, act, _ in out] == [("cd34ef", "dropped")]
    assert feedback.read_rows(root)[0][4] == "landed"


def test_a_good_landed_row_is_untouched(tmp_path):
    root = _root(tmp_path)
    sha = _git(root, "rev-parse", "main")
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("a1b2c3", sha=sha)) + "\n")
    assert feedback.fb_repair_landed(root, apply=True) == []
    assert feedback.read_rows(root)[0][10] == sha


def test_the_cli_repair_branch_reports_and_files_no_note(tmp_path, monkeypatch, capsys):
    import types
    from swarm import cli
    root = _root(tmp_path)
    (root / "FEEDBACK.tsv").write_text("\t".join(_row("cd34ef", sha="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")) + "\n")
    monkeypatch.setattr(cli, "ROOT", root)
    cli.cmd_feedback(types.SimpleNamespace(text=["repair"], apply=False))
    out = capsys.readouterr().out
    assert "repair dry: repointed 0, dropped 1" in out
    assert feedback.read_rows(root)[0][4] == "landed"
