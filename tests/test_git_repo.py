# merged from test_git_repo_1228.py
"""Real git repository of a queue job at start, telemetry column, and read-only no-branch receipts."""
import json
import pathlib
import sqlite3
import subprocess
import sys


REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import queue, telemetry as T, telemetry_ingest


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def _repo(path):
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("base\n")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-qm", "base")
    return path


def test_worktree_under_tmp_resolves_the_repository(tmp_path):
    repo = _repo(tmp_path / "repo")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/project.git")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "lane/x-swarm", str(wt))
    assert queue.git_repo(wt) == "project"
    assert queue.git_repo(repo) == "project"


def test_clone_of_a_local_checkout_uses_that_checkouts_origin(tmp_path):
    source = _repo(tmp_path / "source")
    _git(source, "remote", "add", "origin", "git@github.com:acme/real-repo.git")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(source), str(clone)], check=True, capture_output=True, text=True)
    assert _git(clone, "remote", "get-url", "origin") == str(source)
    assert queue.git_repo(clone) == "real-repo"


def test_repository_without_origin_uses_the_main_checkout_folder(tmp_path):
    repo = _repo(tmp_path / "named-repo")
    assert queue.git_repo(repo) == "named-repo"
    wt = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-q", "-b", "lane/wt-swarm", str(wt))
    assert queue.git_repo(wt) == "named-repo"


def test_plain_folder_and_missing_folder_are_empty(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert queue.git_repo(plain) == ""
    assert queue.git_repo(tmp_path / "missing") == ""
    assert queue.git_repo("") == ""


def test_git_failure_never_raises_or_is_recorded(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("git", 1)
    monkeypatch.setattr(queue.subprocess, "run", boom)
    assert queue.git_repo(tmp_path) == ""


def test_old_jobs_rows_get_a_nullable_git_repo_column(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, repo TEXT)")
    con.execute("INSERT INTO jobs (id, job, lane, repo) VALUES ('old-1','old-1','fw','wt')")
    con.execute("PRAGMA user_version=29")
    con.commit(); con.close()
    con = T.connect()
    try:
        assert con.execute("PRAGMA user_version").fetchone() == (len(T.MIGRATIONS),)
        assert con.execute("SELECT job, repo, git_repo FROM jobs WHERE id='old-1'").fetchone() == ("old-1", "wt", None)
    finally:
        con.close()


def test_read_only_and_applied_live_receipt_texts(tmp_path):
    from swarm.app import runner
    run = runner()
    base = {"id": "no-worktree-1", "opts": {}}
    assert run.receipt({**base, "id": "ro-scan-1", "brief": "cwd: /w\nlane: any\nScan the repo and report; read-only."}, None) == "no branch, read-only"
    assert run.receipt({**base, "id": "ro-plan-1", "brief": "cwd: /w\nlane: any\nPlan the refactor; do not write code."}, None).startswith("no branch, read-only")
    assert run.receipt({**base, "id": "ro-rv-1", "brief": "cwd: /w\nlane: any\nReview the change."}, None).startswith("no branch, read-only")
    assert run.receipt({**base, "id": "build-no-change-1", "brief": "cwd: /w\nlane: any\nFix the bug."}, None).startswith("no branch, applied live")


def test_read_only_receipt_still_counts_as_a_success(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "out").mkdir()
    row = lambda job, det: ["t", "fw", job, "ok", det, "10s"]
    assert telemetry_ingest.status_success(row("ro-1", "no branch, read-only")) is True
    assert telemetry_ingest.status_success(row("apply-1", "no branch, applied live")) is True


def test_receipt_json_records_git_repo_beside_base_sha(tmp_path):
    from swarm.app import runner
    run = runner()
    task = {"id": "repo-receipt-1", "git_repo": "project", "tree": ("/repo", "/wt", "lane/repo-receipt-1-swarm", "base999")}
    run._emit_receipt("fireworks", task, "ok", "commits=1", 100.0, 110.0, "r.log", out_dir=tmp_path)
    rec = json.loads((tmp_path / "repo-receipt-1.json").read_text())
    assert rec["git_repo"] == "project" and rec["base_sha"] == "base999"


def test_fill_carries_git_repo_from_settings_to_jobs(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        con.execute("INSERT INTO jobs (id, job, lane) VALUES ('j1', 'j1', 'fw')")
        telemetry_ingest.fill(con, {"fw": {"model": "fireworks/x"}}, ids=("j1",), rec={"git_repo": "project"})
        assert con.execute("SELECT git_repo FROM jobs WHERE id='j1'").fetchone() == ("project",)
    finally:
        con.close()
