"""ASKS 1109: lands.repaired_brief counts a real repair of that landing, not normal follow-up work.

Within 7 days of a landing, a later landed row is a repair only when it is a fix of the same brief
(its id or -cont/-retry/-rq/-again/-r chain), names the earlier merge sha in its brief id, branch or
job names, or the earlier landing was reverted and the later row is on the same ask or names the
earlier brief. A same-ask follow-up with none of those stays repaired=NULL (asked_again_ts still fills).
On the old code the same-ask follow-ups (bf-502-*, bf-507-*) were filled as repaired.
"""
import sqlite3
import subprocess

from swarm.core import telemetry_ingest as ingest


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _job(con, rid, brief, ask, started, ended):
    con.execute("INSERT INTO jobs (id, job, brief_id, ask_id, started, queued, ended) VALUES (?,?,?,?,?,?,?)",
                (rid, brief, brief, str(ask), started, started, ended))


def test_repaired_brief_counts_real_repairs_not_same_ask_followups(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@localhost")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "lane/bf-501-base-swarm")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "a")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "lane/bf-501-base-swarm", "-m", "merge a")
    merge_a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "revert", "-m", "1", "--no-edit", "HEAD")
    revert_a = _git(repo, "rev-parse", "HEAD")
    gdir = str(repo / ".git")

    sha_b, sha_c, sha_d, sha_e, sha_one, sha_seven, sha_f = ("b" * 40, "c" * 40, "d" * 40, "e" * 40,
                                                              "1" * 40, "7" * 40, "f" * 40)
    sha_repair = "bf-505-repair-" + sha_e
    # (brief, ask, merge_sha, land ts, job started, job ended)
    rows = [
        ("bf-501-base", 501, merge_a, "2026-12-20T10:30Z", "2026-12-20T10:00Z", "2026-12-20T10:30Z"),
        ("bf-501-nextstep", 501, sha_f, "2026-12-20T11:30Z", "2026-12-20T11:00Z", "2026-12-20T11:30Z"),
        ("bf-502-follow", 502, sha_b, "2026-12-20T12:00Z", "2026-12-20T11:30Z", "2026-12-20T12:00Z"),
        ("bf-502-part2", 502, sha_c, "2026-12-20T14:00Z", "2026-12-20T13:30Z", "2026-12-20T14:00Z"),
        ("bf-503-target", 503, sha_d, "2026-12-20T15:00Z", "2026-12-20T14:30Z", "2026-12-20T15:00Z"),
        ("bf-503-target-fix", 503, sha_f, "2026-12-20T16:00Z", "2026-12-20T15:30Z", "2026-12-20T16:00Z"),
        ("bf-504-sha", 504, sha_e, "2026-12-20T17:00Z", "2026-12-20T16:30Z", "2026-12-20T17:00Z"),
        (sha_repair, 505, sha_f, "2026-12-20T18:00Z", "2026-12-20T17:30Z", "2026-12-20T18:00Z"),
        ("bf-506-chain", 506, sha_one, "2026-12-20T19:00Z", "2026-12-20T18:30Z", "2026-12-20T19:00Z"),
        ("bf-506-chain-again", 506, sha_f, "2026-12-21T19:00Z", "2026-12-21T18:30Z", "2026-12-21T19:00Z"),
        ("bf-507-alpha", 507, sha_seven, "2026-12-22T10:00Z", "2026-12-22T09:30Z", "2026-12-22T10:00Z"),
        ("bf-507-beta", 507, sha_f, "2026-12-22T12:00Z", "2026-12-22T11:30Z", "2026-12-22T12:00Z"),
    ]
    con = sqlite3.connect(tmp_path / "t.db")
    try:
        con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, ts TEXT, outcome TEXT, reverted_sha TEXT, repaired_brief TEXT, repaired_ts TEXT, asked_again_ts TEXT)")
        con.execute("CREATE TABLE jobs (id TEXT, job TEXT, brief_id TEXT, ask_id TEXT, started TEXT, queued TEXT, ended TEXT)")
        for n, (brief, ask, sha, ts, started, ended) in enumerate(rows):
            rid = f"r{n}"
            _job(con, rid, brief, ask, started, ended)
            con.execute("INSERT INTO lands VALUES (?,?,?,?,?, ?,NULL,NULL,NULL,NULL,NULL)",
                        (brief, gdir, f"lane/{brief}-swarm", sha, rid, ts))
        con.commit()
        ingest.fill_after_lands(con, root=tmp_path)
        got = {r[0]: r[1:] for r in con.execute(
            "SELECT brief_id, reverted_sha, repaired_brief, repaired_ts, asked_again_ts FROM lands").fetchall()}
    finally:
        con.close()
    # reverted + same-ask later landing repairs bf-501; -fix and -again chain repair bf-503/bf-506;
    # the sha-named bf-505 row repairs bf-504. Same-ask follow-ups bf-502/bf-507 are not repairs.
    assert got["bf-501-base"] == (revert_a, "bf-501-nextstep", "2026-12-20T11:30Z", "2026-12-20T11:00Z")
    assert got["bf-502-follow"] == (None, None, None, "2026-12-20T13:30Z")
    assert got["bf-503-target"] == (None, "bf-503-target-fix", "2026-12-20T16:00Z", "2026-12-20T15:30Z")
    assert got["bf-504-sha"] == (None, sha_repair, "2026-12-20T18:00Z", None)
    assert got["bf-506-chain"] == (None, "bf-506-chain-again", "2026-12-21T19:00Z", "2026-12-21T18:30Z")
    assert got["bf-507-alpha"] == (None, None, None, "2026-12-22T11:30Z")
    for brief in ("bf-501-nextstep", "bf-502-part2", "bf-503-target-fix", sha_repair, "bf-506-chain-again", "bf-507-beta"):
        assert got[brief] == (None, None, None, None), brief
