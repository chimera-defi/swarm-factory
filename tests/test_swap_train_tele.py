"""Strangler swap 4: telemetry.db carries the unified task tables, merge_train refuses undo-listed
branches and records a landing in the task table.

Hermetic: temp dirs and a fixed routing.json only (conftest/swarm_stack), no live state.
"""
import pathlib
import sys
import time

from conftest import lane, mkrepo, point_root
from fixtures_land import add_worktree, land_cfg, make_branch, ready

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import task as task_store  # noqa: E402

TASK_TABLES = {"task", "attempt", "message"}
LANE_DEF = lane(tool="opencode", model="test/plain", gateway="test", cap=1, privacy="any")


def _stack(swarm_stack, **kw):
    return swarm_stack({"plain": LANE_DEF}, **kw)


def _tables(con):
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_telemetry_init_adds_task_tables_without_data_loss(tmp_path):
    from swarm.core import telemetry as T

    p = tmp_path / "telemetry.db"
    con = T.connect(path=p)
    try:
        tables = _tables(con)
        assert {"jobs", "meter", "job_settings"} <= tables, tables
        assert TASK_TABLES <= tables, tables - TASK_TABLES
        con.execute("INSERT INTO jobs (id, job, lane, ended, ok) VALUES ('j1','job1','l1','2026-01-01T00:00Z',1)")
        con.commit()
    finally:
        con.close()

    con2 = T.connect(path=p)   # a second init (already at the newest user_version) must not drop anything
    try:
        tables2 = _tables(con2)
        assert {"jobs", "meter", "job_settings"} <= tables2, tables2
        assert TASK_TABLES <= tables2, tables2 - TASK_TABLES
        assert con2.execute("SELECT count(*) FROM jobs WHERE id='j1'").fetchone()[0] == 1
    finally:
        con2.close()


def test_merge_train_refuses_undo_blocklisted_branch(swarm_stack, tmp_path):
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "undo", [("u.txt", "damaged work\n")])
    add_worktree(root, repo, "undo")
    ready(root, "undo", "land")
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "UNDO_BRANCHES.txt").write_text("# operator undo list\nlane/undo-swarm\n")

    before = merge_train.git(str(repo), "rev-parse", "main")
    out = merge_train.run_tick(root=root, cfg=land_cfg(repo), now=time.time())

    assert "refused" in out and "undo list" in out, out
    assert merge_train.git(str(repo), "rev-parse", "main") == before, "a blocked branch must not move main"
    assert not (repo / "u.txt").exists(), "a blocked branch must not merge"


def test_merge_train_refuses_listed_ref_and_lands_unlisted(swarm_stack, tmp_path):
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "undo", [("u.txt", "damaged work\n")])
    make_branch(repo, "good", [("g.txt", "fine work\n")])
    make_branch(repo, "dropped", [("d.txt", "superseded work\n")])
    for name in ("undo", "good", "dropped"):
        add_worktree(root, repo, name)
        ready(root, name, "land")
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "UNDO_BRANCHES.txt").write_text("# operator undo list\norigin/lane/undo-swarm\n")
    (root / "dropped.tsv").write_text("lane/dropped-swarm\tsuperseded\n")

    out = ""
    for _ in range(3):
        out += merge_train.run_tick(root=root, cfg=land_cfg(repo), now=time.time())
    assert "refused (on the undo list)" in out and "lane/good-swarm" in out, out
    assert (repo / "g.txt").exists(), "an unlisted branch must land"
    assert not (repo / "u.txt").exists(), "a listed branch must not land"
    assert not (repo / "d.txt").exists(), "a dropped branch must not land"


def test_successful_merge_records_landing_in_task_table(swarm_stack, tmp_path):
    st = _stack(swarm_stack)
    root = st.root
    from swarm.core.landing import train as merge_train
    point_root(root, merge_train)
    repo = mkrepo(tmp_path / "repo")
    make_branch(repo, "rec", [("r.txt", "landed work\n")])
    add_worktree(root, repo, "rec")
    ready(root, "rec", "land")

    db = root / "telemetry.db"
    assert task_store.open_task(db, "rec", project="proj", ask="build it",
                                branch="lane/rec-swarm", step="built") is True
    src = merge_train.git(str(repo), "rev-parse", "lane/rec-swarm")

    out = merge_train.run_tick(root=root, cfg=land_cfg(repo), now=time.time())

    assert ": merged " in out, out
    landed = merge_train.git(str(repo), "rev-parse", "main")
    row = task_store.get_task(db, "rec")
    assert row is not None and row["state"] == "landed", row
    assert row["source_sha"] == src and row["landed_sha"] == landed, row
