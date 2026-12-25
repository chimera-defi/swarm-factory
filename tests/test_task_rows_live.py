"""run.py fills the telemetry.db task/attempt tables from the live queue: a taken brief opens a task and marks
it running, each job end records an attempt and sets built/failed, and a requeue reuses the same task.

Hermetic: temp ROOT, a temp git repo and a fixed routing.json (conftest/swarm_stack); no live state.
Run: uv run --frozen python -m pytest tests/test_task_rows_live.py -q
"""
import os
import pathlib
import sqlite3
import sys
import time

from conftest import lane, mkrepo

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import task as core  # noqa: E402

LANES = {"any": lane(tool="opencode", model="test/any", gateway="test", cap=1, privacy="any")}


def _cells(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _queued(root, tid, cwd, body="Fix the bug in foo.py and run its test.\n"):
    f = pathlib.Path(root) / "queue" / f"{tid}.md"
    f.write_text(f"cwd: {cwd}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)   # take() ignores briefs younger than 5 s
    return f


def test_take_end_requeue_land_fills_the_task_tables(swarm_stack, tmp_path):
    stack = swarm_stack(LANES)
    root, run = stack.root, stack.load("run")
    repo = mkrepo(tmp_path / "repo")
    db = run._task_db()

    run.running.clear(); run.active.update({k: 0 for k in run.active})
    _queued(root, "foo", repo)

    # 1. take: the brief is claimed and the task row opens at running
    task = run.take("any")
    assert task and task["id"] == "foo", task
    run._task_open("any", task)
    row = core.get_task(db, "foo")
    assert row and row["step"] == "running" and row["state"] == "open", row
    assert row["project"] == run.repo_root(str(repo)), row
    assert row["branch"] == "lane/foo-swarm", row
    assert row["owner"], row

    # 2. job end: one attempt row, the step goes failed on a failure
    t0 = time.time()
    run._task_end("any", task, "fail rc=1", "boom", t0, t0 + 5)
    assert _cells(db, "SELECT number, lane, result FROM attempt WHERE task='foo'") == [(1, "any", "fail rc=1")]
    assert core.get_task(db, "foo")["step"] == "failed"

    # 3. requeue: same task, and the retry attempt adds a row
    assert run.requeue_once(task, "fail rc=1") is True
    assert (root / "queue" / "foo-retry.md").exists()
    os.utime(root / "queue" / "foo-retry.md", (time.time() - 60,) * 2)
    run.running.clear(); run.active.update({k: 0 for k in run.active})
    retry = run.take("any")
    assert retry and retry["id"] == "foo-retry", retry
    run._task_open("any", retry)
    assert _cells(db, "SELECT count(*) FROM task") == [(1,)], "a requeue must not open a second task"
    run._task_end("any", retry, "ok", "commits=1", t0 + 10, t0 + 20)
    assert _cells(db, "SELECT number, result FROM attempt WHERE task='foo' ORDER BY number") == [(1, "fail rc=1"), (2, "ok")]
    assert _cells(db, "SELECT step FROM task WHERE id='foo'") == [("built",)]

    # 4. task writes add no STATUS.tsv line of their own
    assert (root / "STATUS.tsv").read_text() == ""

    # 5. the id merge_train passes to land_task and archive_land passes to archive_task folds onto the same row
    import merge_train, archive_land
    from swarm.core.landing import restack as rebase
    branch = "lane/foo-retry-swarm"
    merge_id = merge_train._base_tid(rebase.tid(branch))     # merge_train: _task.land_task(db, tid, ...)
    archive_id = archive_land.job_of(branch)                 # archive_land: task_store.archive_task(db, job_id, ...)
    assert core.canonical(merge_id) == core.canonical(archive_id) == "foo", (merge_id, archive_id)
    assert core.land_task(db, merge_id, source_sha="src", landed_sha="ld") is True
    row = core.get_task(db, archive_id)   # read back through the other caller's id
    assert row["state"] == "landed" and row["step"] == "merged", row
    assert row["source_sha"] == "src" and row["landed_sha"] == "ld", row

    # 6. a follow-up of landed work reopens the row
    core.open_task(db, "foo-r2", project="p", branch="lane/foo-r2-swarm")
    row = core.get_task(db, "foo")
    assert (row["state"], row["branch"], row["landed_sha"]) == ("open", "lane/foo-r2-swarm", "ld"), row


def test_a_proven_landing_by_any_route_closes_the_task(tmp_path):
    from swarm.core import telemetry
    db = tmp_path / "telemetry.db"; con = telemetry.connect(path=db)
    for tid, step in (("byhand", "built"), ("tidied", "built"), ("again", "built"), ("busy", "running"), ("review", "done"), ("ended", "queued")):
        core.open_task(db, tid, project="p"); core.set_step(db, tid, step)
    core.close_gone(db, ["busy"], quiet_min=-5)
    core.archive_task(db, "tidied", why="merged")
    now = core.get_task(db, "byhand")["changed"]
    con.executemany("INSERT INTO lands (brief_id, merge_sha, basis, ts) VALUES (?,?,'proof',?)",
                    [("byhand-r2", "m1", now), ("tidied", "m2", now), ("again", "m3", "2000-01-01T00:00Z"), ("busy", "m4", now), ("ended", "m5", now)])
    telemetry._land_tasks(con); con.commit()
    got = {t: (core.get_task(db, t)["state"], core.get_task(db, t)["landed_sha"]) for t in ("byhand", "tidied", "again", "busy", "review", "ended")}
    assert got == {"byhand": ("landed", "m1"), "tidied": ("landed", "m2"), "again": ("open", None), "busy": ("open", None), "review": ("closed", None), "ended": ("landed", "m5")}


def test_dated_sweeps_stay_apart():
    assert core.canonical("sec-foo-t122321") == "sec-foo-t122321"
    assert core.canonical("sec-foo-t122321-rq-retry") == "sec-foo-t122321"
    assert core.canonical("foo-rq2") == "foo"


def test_only_accepted_work_is_built(swarm_stack, monkeypatch):
    """worker() records the outcome after its noop, review and accept checks; landing acts on "built"."""
    run = swarm_stack(LANES).load("run")
    want = {"ok": "built", "reviewed": "done", "no_work": "done", "noop": "failed", "missing_output": "failed",
            "check_failed": "failed", "fail rc=1": "failed", "quota": "queued", "requeued": "queued", "held: disk": "queued",
            "cancelled": "cancelled"}
    assert {s: run._task_step(s) for s in want} == want
    import inspect
    src = inspect.getsource(run._finish)
    assert "gate=lambda: _run.accept(lane, task, state) if state" in src
    closing = inspect.getsource(run.close_job)
    gate_at = closing.index("why = gate() if gate else None")
    assert gate_at < closing.index("_run._task_end(", gate_at)
    db = run._task_db()
    core.open_task(db, "boxed", project="p")
    run._task_end("any", {"id": "boxed", "box_id": "b1"}, "ok", "no-change", 1, 2)
    assert _cells(db, "SELECT where_ran, result FROM attempt WHERE task='boxed'") == [("box", "no-change")]
    assert core.get_task(db, "boxed")["step"] == "done"
    core.open_task(db, "scan", project="p", kind="scan")
    run._task_end("any", {"id": "scan"}, "ok", "no branch, applied live", 1, 2)
    assert core.get_task(db, "scan")["state"] == "closed"
