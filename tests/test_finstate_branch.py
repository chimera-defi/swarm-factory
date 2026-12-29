"""Job-finish branch state: the finishing job records open-with-owner, landed or archived-with-reason per branch it creates."""
import pathlib

from conftest import git, mkrepo
from swarm.core.landing import archive as A, proof


def _task(tid, repo, branch):
    return {"id": tid, "cwd": str(repo), "tree": (str(repo), str(repo), branch, "main"),
            "opts": {}, "box_refs": []}


def test_finish_records_an_open_branch_with_its_owner(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/x-swarm", "main")
    (repo / "x.txt").write_text("x")
    git(repo, "add", "x.txt")
    git(repo, "commit", "-qm", "x")
    git(repo, "checkout", "-q", "main")
    A.finish_branches(tmp_path, _task("x", repo, "lane/x-swarm"))
    assert git(repo, "rev-parse", "-q", "--verify", "lane/x-swarm").strip()
    import sqlite3
    con = sqlite3.connect(tmp_path / "telemetry.db")
    try:
        row = con.execute("SELECT id, owner, branch, state FROM task WHERE branch='lane/x-swarm'").fetchone()
    finally:
        con.close()
    assert row and row[1] == "x" and row[3] == "open", row


def test_finish_records_a_landed_branch(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/y-swarm", "main")
    (repo / "y.txt").write_text("y")
    git(repo, "add", "y.txt")
    git(repo, "commit", "-qm", "y")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "land y", "lane/y-swarm")
    A.finish_branches(tmp_path, _task("y", repo, "lane/y-swarm"))
    assert "lane/y-swarm" in proof.landed_set(tmp_path)
    rows = [r for r in proof.ledger(tmp_path) if r[2] == "lane/y-swarm"]
    assert rows and rows[-1][6], rows


def test_finish_records_an_archived_branch_with_its_reason(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/z-swarm", "main")
    (repo / "z.txt").write_text("z")
    git(repo, "add", "z.txt")
    git(repo, "commit", "-qm", "z")
    sha = git(repo, "rev-parse", "lane/z-swarm").strip()
    git(repo, "update-ref", "-m", "archive: superseded by w", f"refs/archive/lane/z-swarm", sha)
    git(repo, "update-ref", "-d", "refs/heads/lane/z-swarm")
    A.finish_branches(tmp_path, _task("z", repo, "lane/z-swarm"))
    rows = [r for r in proof.ledger(tmp_path) if r[2] == "lane/z-swarm"]
    assert rows and rows[-1][5].strip(), rows


def test_close_job_wires_the_branch_state_recording(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/w-swarm", "main")
    (repo / "w.txt").write_text("w")
    git(repo, "add", "w.txt")
    git(repo, "commit", "-qm", "w")
    git(repo, "checkout", "-q", "main")
    import types
    from swarm.core import execute
    stub = types.SimpleNamespace(note=lambda *a, **k: None, _task_end=lambda *a, **k: None,
                                 end_cancelled=lambda *a, **k: None, scrub=lambda t: t)
    monkeypatch.setattr(execute, "_run", stub, raising=False)
    monkeypatch.setattr(execute, "ROOT", tmp_path, raising=False)
    task = {"id": "w", "cwd": str(repo), "tree": (str(repo), str(repo), "lane/w-swarm", "main"),
            "opts": {"branch": "lane/w-swarm"}, "box_refs": []}
    execute.close_job("lane", task, "ok", "done", receipt=False, task_state=False)
    import sqlite3
    con = sqlite3.connect(tmp_path / "telemetry.db")
    try:
        row = con.execute("SELECT id, owner, branch, state FROM task WHERE branch='lane/w-swarm'").fetchone()
    finally:
        con.close()
    assert row and row[1] == "w" and row[3] == "open", row


def test_finish_records_the_actual_ref_of_a_dropped_branch(tmp_path, monkeypatch):
    from fixtures_land import make_branch
    repo = mkrepo(tmp_path / "repo")
    name = make_branch(repo, "d", [("d.txt", "work")])
    (tmp_path / "dropped.tsv").write_text(f"{name}\tsuperseded\n")
    A.finish_branches(tmp_path, _task("d", repo, name))
    row, = proof.ledger(tmp_path)
    assert row[5] == "superseded"
    assert row[4] == proof.lane_ref(repo, name)
    assert git(repo, "rev-parse", row[4]).strip() == row[3]
    (tmp_path / "STATUS.tsv").write_text("2026-01-01T00:00Z\tplain\td\tdropped\t\n")
    items, _ = A.plan(tmp_path, repo)
    with monkeypatch.context() as patch:
        patch.setattr(A.landing_state, "archive_branch", lambda *args, **kwargs: False)
        assert A.apply(tmp_path, repo, items)[0] == []
        assert proof.ledger(tmp_path)[-1][4] == proof.lane_ref(repo, name)
    assert A.apply(tmp_path, repo, items)[0] == [name]
    assert proof.ledger(tmp_path)[-1][4] == proof.lane_ref(repo, name) == "refs/archive/" + name


def test_finish_logs_failed_branch_and_continues(tmp_path, monkeypatch, caplog):
    seen = []
    def record(root, task, name, *args):
        seen.append(name)
        if name == "lane/a-swarm": raise OSError()
    monkeypatch.setattr(A, "_finish_one", record)
    task = _task("build", tmp_path, "lane/a-swarm")
    task["box_refs"] = ["lane/b-swarm"]
    A.finish_branches(tmp_path, task)
    assert seen == ["lane/a-swarm", "lane/b-swarm"]
    assert all(word in caplog.text for word in ("build", "lane/a-swarm", "OSError"))


def test_job_completion_logs_a_failed_branch_record_and_goes_on(tmp_path, monkeypatch, caplog):
    from swarm.core import execute

    def fail(root, task): raise OSError()
    monkeypatch.setattr(A, "finish_branches", fail)
    monkeypatch.setattr(execute, "ROOT", tmp_path, raising=False)
    execute._record_states({"id": "build"})
    assert "branch state job=build failed: OSError" in caplog.text


def test_finish_keeps_an_unlanded_branch_open_after_a_closed_review_task(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/rv-rev1-swarm", "main")
    (repo / "r.txt").write_text("r")
    git(repo, "add", "r.txt")
    git(repo, "commit", "-qm", "r")
    git(repo, "checkout", "-q", "main")
    from swarm.core import task as task_store
    db = tmp_path / "telemetry.db"
    task_store.open_task(db, "rv-rev1", project="repo", kind="review", owner="rv-rev1", branch="lane/rv-rev1-swarm")
    task_store.set_step(db, "rv-rev1", "done")
    A.finish_branches(tmp_path, _task("rv-rev1", repo, "lane/rv-rev1-swarm"))
    import sqlite3
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT id, owner, branch, state FROM task WHERE branch='lane/rv-rev1-swarm'").fetchone()
    finally:
        con.close()
    assert row and row[1] == "rv-rev1" and row[3] == "open", row
