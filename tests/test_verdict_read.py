# merged from test_verdictread_916.py
"""ASKS 916: the verdict-read-before-merge landing count and rate (24 h and prior 24 h) on fixtures."""
import datetime as dt
import os
import pathlib
import sqlite3
import subprocess

import pytest

from swarm.addons import pulse

NOW = dt.datetime(2026, 12, 31, 12, 0, 0, tzinfo=dt.timezone.utc)
S = "abcd" * 10
OTHER = "0123" * 10


def _ts(hours_before, minute=0):
    return (NOW - dt.timedelta(hours=hours_before)).replace(minute=minute).strftime("%Y-%m-%dT%H:%MZ")


def _land(db, brief, sha, ts, outcome=""):
    db.execute("INSERT INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts, proof_ts, outcome) VALUES (?,?,?,?,?,?,?,?,?)",
               (brief, "", "lane/x", sha, "", "proof", ts, ts, outcome))
    db.commit()


def _review(root, rid, fam, verdict="land", commit=None, mtime=None):
    (root / "done" / f"{rid}.md").write_text(f"cwd: /tmp\nlane: any\ncommit: {commit or S}\nReview {fam}.\n")
    p = root / "out" / f"{rid}.fw.log"
    p.write_text(f"VERDICT: {verdict}\n")
    if mtime is not None: os.utime(p, (mtime, mtime))


@pytest.fixture()
def swarm(tmp_path):
    root = tmp_path / "swarm"
    (root / "out").mkdir(parents=True)
    (root / "done").mkdir(parents=True)
    db = sqlite3.connect(tmp_path / "telemetry.db")
    db.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, basis TEXT, ts TEXT, proof_ts TEXT, outcome TEXT)")
    db.commit()
    return root, db


def test_a_land_verdict_read_before_the_merge_counts(swarm):
    root, db = swarm
    ts = _ts(10)
    _land(db, "fx-ok-1230", S, ts)
    _review(root, "rv-fx-ok-1230", "fx-ok-1230", mtime=(NOW - dt.timedelta(hours=11)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"] == (1, 1, 100.0)
    assert w["prior"] == (0, 0, None)


def test_a_later_drop_before_the_merge_overrides_an_earlier_land(swarm):
    root, db = swarm
    _land(db, "fx-over-1230", S, _ts(10))
    _review(root, "rv-fx-over-1230", "fx-over-1230", mtime=(NOW - dt.timedelta(hours=11)).timestamp())
    _review(root, "rv2-fx-over-1230", "fx-over-1230", verdict="drop", mtime=(NOW - dt.timedelta(hours=10, minutes=30)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"] == (1, 0, 0.0)


def test_a_drop_verdict_or_a_late_log_or_a_foreign_head_is_not_read(swarm):
    root, db = swarm
    ts = _ts(10)
    _land(db, "fx-drop-1230", S, ts)
    _review(root, "rv-fx-drop-1230", "fx-drop-1230", verdict="drop", mtime=(NOW - dt.timedelta(hours=11)).timestamp())
    _land(db, "fx-late-1230", S, _ts(9))
    _review(root, "rv-fx-late-1230", "fx-late-1230", mtime=(NOW - dt.timedelta(hours=1)).timestamp())   # log written after the landing
    _land(db, "fx-wrong-1230", S, _ts(8))
    _review(root, "rv-fx-wrong-1230", "fx-wrong-1230", commit=OTHER, mtime=(NOW - dt.timedelta(hours=9)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"][0] == 3 and w["24h"][1] == 0 and w["24h"][2] == 0.0


def test_rv2_and_the_prior_window(swarm):
    root, db = swarm
    _land(db, "fx-rv2-1229", S, _ts(30))          # prior 24 h
    _review(root, "rv2-fx-rv2-1229", "fx-rv2-1229", mtime=(NOW - dt.timedelta(hours=31)).timestamp())
    _land(db, "fx-rv2-1230", S, _ts(20))         # last 24 h
    _review(root, "rv2-fx-rv2-1230", "fx-rv2-1230", mtime=(NOW - dt.timedelta(hours=21)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"] == (1, 1, 100.0)
    assert w["prior"] == (1, 1, 100.0)


def test_a_duplicate_or_no_change_landing_row_is_not_a_landing(swarm):
    root, db = swarm
    ts = _ts(10)
    _land(db, "fx-dup-1230", S, ts, outcome="duplicate")
    _review(root, "rv-fx-dup-1230", "fx-dup-1230", mtime=(NOW - dt.timedelta(hours=11)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"] == (0, 0, None)


def test_a_two_parent_merge_counts_a_review_of_its_branch_side_parent(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def g(*a): return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True).stdout.strip()
    g("init", "-q")
    g("config", "user.email", "t@t"); g("config", "user.name", "t")
    (repo / "m").write_text("m\n"); g("add", "."); g("commit", "-qm", "main")
    main = g("rev-parse", "--abbrev-ref", "HEAD")
    g("checkout", "-qb", "lane/b-swarm"); (repo / "b").write_text("b\n"); g("add", "."); g("commit", "-qm", "tip")
    tip = g("rev-parse", "HEAD")
    g("checkout", "-q", main)
    g("merge", "-q", "--no-ff", "lane/b-swarm", "-m", "land")
    merge = g("rev-parse", "HEAD")
    root = tmp_path / "swarm"; (root / "out").mkdir(parents=True); (root / "done").mkdir(parents=True)
    db = sqlite3.connect(tmp_path / "telemetry.db")
    db.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, basis TEXT, ts TEXT, proof_ts TEXT, outcome TEXT)")
    ts = _ts(10)
    db.execute("INSERT INTO lands VALUES (?,?,?,?,?,?,?,?,?)", ("fx-merge-1230", str(repo), "lane/b-swarm", merge, "", "proof", ts, ts, ""))
    db.commit()
    _review(root, "rv-fx-merge-1230", "fx-merge-1230", commit=tip, mtime=(NOW - dt.timedelta(hours=11)).timestamp())
    w = pulse.verdict_read_windows(root, db, NOW)
    assert w["24h"][1] == 1


def test_verdict_read_line_renders_the_two_windows():
    vr = {"24h": (4, 3, 75.0), "prior": (2, 1, 50.0)}
    assert pulse.verdict_read_line(vr) == "verdict read before merge: 24h 3/4 (75%) | prior 24h 1/2 (50%)"
    assert pulse.verdict_read_line({"24h": None}) is None
    assert pulse.verdict_read_line(None) is None
