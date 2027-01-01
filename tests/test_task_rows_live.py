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

from conftest import git, lane, mkrepo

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

    run.running.clear(); run.pools.active.update({k: 0 for k in run.pools.active})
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
    run.running.clear(); run.pools.active.update({k: 0 for k in run.pools.active})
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
    from swarm.core.landing import train as merge_train
    from swarm.core.landing import archive as archive_land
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


def test_a_proven_landing_records_source_branch_and_commit(tmp_path):
    from swarm.core import telemetry
    db = tmp_path / "telemetry.db"; con = telemetry.connect(path=db)
    core.open_task(db, "byhand", project="p", branch="lane/byhand-swarm")
    core.set_step(db, "byhand", "built")
    con.execute("INSERT INTO jobs (id, job, brief_id, head_sha, ended) VALUES ('j1', 'byhand', 'byhand', 'src123', '2026-12-25T10:00Z')")
    now = core.get_task(db, "byhand")["changed"]
    con.execute("INSERT INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts) VALUES (?,?,?,?,?,'proof',?)",
                ("byhand", "/r", "lane/byhand-swarm", "land456", "j1", now))
    telemetry._land_tasks(con); con.commit()
    row = core.get_task(db, "byhand")
    assert (row["state"], row["branch"], row["source_sha"], row["landed_sha"]) == ("landed", "lane/byhand-swarm", "src123", "land456"), row


def test_a_proof_landing_uses_the_lane_tip_without_a_merge_commit(tmp_path):
    """A branch fast-forwarded onto main leaves no merge commit: the tip on main is the landed commit."""
    import datetime as dt
    from swarm.core import telemetry

    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "foo.txt").write_text("foo\n")
    git(repo, "add", "foo.txt")
    git(repo, "commit", "-qm", "foo")
    git(repo, "checkout", "-q", "main")
    base = git(repo, "rev-parse", "main").strip()
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    git(repo, "merge", "-q", "--ff-only", "lane/foo-swarm")
    assert git(repo, "rev-parse", "main").strip() == tip

    db = tmp_path / "telemetry.db"; con = telemetry.connect(path=db)
    con.execute("INSERT INTO jobs (id, job, brief_id, success, base_sha, ended) VALUES ('j1','foo','foo',1,?,'2099-12-26T01:00Z')", (base,)); con.commit()   # it recorded no commit of its own
    core.open_task(db, "foo", project="p"); core.set_step(db, "foo", "built")
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    assert telemetry.credit_lands(con, root=tmp_path, now=now, briefs=["foo"], cwds={"foo": str(repo)}) == 1
    con.commit(); land = lambda: tuple(con.execute("SELECT merge_sha, ts FROM lands WHERE brief_id='foo'").fetchone())
    assert land() == (tip, "2099-12-26T02:00Z"), "dated by its proof, not by when the commit was written"
    assert telemetry.lands_backfill_ts(con) == 0 and land()[1] == "2099-12-26T02:00Z"
    git(repo, "update-ref", "refs/archive/lane/foo-swarm", tip); git(repo, "branch", "-D", "lane/foo-swarm")
    assert telemetry.lands_backfill_ts(con) == 0 and land()[1] == "2099-12-26T02:00Z", "same once landing has archived the branch"
    assert core.get_task(db, "foo")["source_sha"] == tip, core.get_task(db, "foo")
    con.close()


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


def test_lands_ts_is_the_merge_commit_time_and_proof_ts_keeps_the_proof(tmp_path):
    """fx-lands-ts: lands.ts records when the merge happened (the merge commit's own time), not when landing was proven."""
    import subprocess
    from swarm.core import telemetry

    repo = mkrepo(tmp_path / "repo")
    env = dict(os.environ, GIT_COMMITTER_DATE="2026-12-20T10:00:00+00:00", GIT_AUTHOR_DATE="2026-12-20T09:00:00+00:00")
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "merge me"], check=True, env=env)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    assert telemetry._commit_minute(str(repo), sha) == "2026-12-20T10:00Z"
    assert telemetry._commit_minute(str(repo), "") is None
    assert telemetry._commit_minute(str(repo), "0" * 40) is None

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, basis TEXT, ts TEXT, proof_ts TEXT)")
    con.execute("INSERT INTO lands VALUES ('b1',?,NULL,?,NULL,'proof','2026-12-26T01:00Z','2026-12-26T01:00Z')", (str(repo), sha))
    con.commit()
    assert telemetry.lands_backfill_ts(con) == 1
    row = con.execute("SELECT ts, proof_ts FROM lands WHERE brief_id='b1'").fetchone()
    assert row == ("2026-12-20T10:00Z", "2026-12-26T01:00Z"), row   # merge time in ts, proof kept in proof_ts
    assert telemetry.lands_backfill_ts(con) == 0                      # idempotent
    con.close()

    db = tmp_path / "telemetry.db"
    con = telemetry.connect(path=db)
    for tid in ("stale", "fresh"):
        core.open_task(db, tid, project="p"); core.set_step(db, tid, "built")
    now = core.get_task(db, "fresh")["changed"]
    con.executemany("INSERT INTO lands (brief_id, merge_sha, basis, ts, proof_ts) VALUES (?,?,'proof',?,?)",
                    [("stale", "m1", now, "2000-01-01T00:00Z"), ("fresh", "m2", now, now)])
    telemetry._land_tasks(con); con.commit()
    assert core.get_task(db, "stale")["state"] == "open"   # the proof gate reads proof_ts, not the merge time in ts
    assert core.get_task(db, "fresh")["state"] == "landed"
    con.close()
