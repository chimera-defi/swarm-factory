
"""ASKS 915: a proof landing (hand merge or owner PR merge) records source branch, source commit and
landed commit in the same step: one credit_lands call lands the task with all three."""
import datetime as dt
import pathlib
import sqlite3

from conftest import git, mkrepo


def _credit(repo, brief="foo", job="foo", head=True):
    import tempfile
    from swarm.core import telemetry, task as core
    tmp = pathlib.Path(tempfile.mkdtemp())
    root = tmp / "root"; (root / "done").mkdir(parents=True)
    (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nlane: any\nfix\n")
    db = root / "telemetry.db"; con = telemetry.connect(path=db)
    tip = git(repo, "rev-parse", f"lane/{job}-swarm").strip()
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j1',?,?,1,?,?,'2026-12-25T10:00Z')",
                (job, brief, tip if head else "", tip)); con.commit()
    core.open_task(db, brief, project="p", branch=f"lane/{job}-swarm"); core.set_step(db, brief, "built")
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    added = telemetry.credit_lands(con, root=root, now=now, briefs=[brief], cwds={job: str(repo)})
    con.commit()
    lands = con.execute("SELECT branch, merge_sha FROM lands WHERE brief_id=?", (brief,)).fetchall()
    row = core.get_task(db, brief)
    con.close()
    return added, lands, row


def test_a_hand_squash_merge_records_all_three_in_the_same_step(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); git(repo, "add", "f.txt"); git(repo, "commit", "-qm", "work")
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--squash", "lane/foo-swarm"); git(repo, "commit", "-qm", "hand squash merge")
    squash = git(repo, "rev-parse", "main").strip()

    added, lands, row = _credit(repo)
    assert added == 1, lands
    assert lands == [("lane/foo-swarm", squash)], lands
    assert (row["state"], row["step"]) == ("landed", "merged"), row
    assert row["branch"] == "lane/foo-swarm", row
    assert row["source_sha"] == tip, row
    assert row["landed_sha"] == squash, row


def test_a_train_row_merge_beats_the_tip_fallback_in_the_same_step(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); git(repo, "add", "f.txt"); git(repo, "commit", "-qm", "work")
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--ff-only", "lane/foo-swarm")
    (repo / "m.txt").write_text("m\n"); git(repo, "add", "m.txt"); git(repo, "commit", "-qm", "train merge")
    merged = git(repo, "rev-parse", "main").strip()

    import json as _json
    import tempfile
    from swarm.core import telemetry, task as core
    tmp = pathlib.Path(tempfile.mkdtemp())
    root = tmp / "root"; (root / "done").mkdir(parents=True)
    (root / "done" / "foo.md").write_text(f"cwd: {repo}\nlane: any\nfix\n")
    gd = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    _json.dump({"branches": {"lane/foo-swarm": {"state": "merged", "note": "resolver output lane/res landed ok", "src": tip},
                             "lane/res": {"note": "merged by train", "sha": merged, "repo": gd}}}, open(root / "train.json", "w"))
    db = root / "telemetry.db"; con = telemetry.connect(path=db)
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j1','foo','foo',1,?,?,'2026-12-25T10:00Z')", (tip, "")); con.commit()
    core.open_task(db, "foo", project="p", branch="lane/foo-swarm"); core.set_step(db, "foo", "built")
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    added = telemetry.credit_lands(con, root=root, now=now, briefs=["foo"], cwds={"foo": str(repo)})
    con.commit()
    lands = con.execute("SELECT merge_sha FROM lands WHERE brief_id='foo'").fetchall()
    row = core.get_task(db, "foo")
    con.close()
    assert added == 1, lands
    assert lands == [(merged,)], lands
    assert row["landed_sha"] == merged, row   # the train row's merge, not the lane tip fallback
    assert row["source_sha"] == tip, row


def test_an_owner_pr_merge_commit_records_all_three_in_the_same_step(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); git(repo, "add", "f.txt"); git(repo, "commit", "-qm", "work")
    tip = git(repo, "rev-parse", "lane/foo-swarm").strip()
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "Merge PR lane/foo-swarm", "lane/foo-swarm")
    mergec = git(repo, "rev-list", "-1", "--merges", "main").strip()

    added, lands, row = _credit(repo)
    assert added == 1, lands
    assert lands == [("lane/foo-swarm", mergec)], lands
    assert (row["state"], row["step"]) == ("landed", "merged"), row
    assert row["branch"] == "lane/foo-swarm", row
    assert row["source_sha"] == tip, row
    assert row["landed_sha"] == mergec, row
