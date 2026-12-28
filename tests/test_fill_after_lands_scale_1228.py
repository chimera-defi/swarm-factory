"""The after-landing fill must stay one pass: a repo main log of hundreds of commits and hundreds of un-landed rows used to rebuild proof.reverted() per commit index (O(n^2) per land) and re-parse every land ts per row."""
import sqlite3
import subprocess
import time

from swarm.core import telemetry_ingest as ingest


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def test_fill_after_lands_stays_fast_over_a_long_main_log(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@localhost")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    for i in range(400):
        _git(repo, "commit", "--allow-empty", "-m", f"c{i}")
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, merge_sha TEXT, ts TEXT, outcome TEXT, reverted_sha TEXT, repaired_brief TEXT, repaired_ts TEXT, asked_again_ts TEXT)")
    con.execute("CREATE TABLE jobs (id TEXT, job TEXT, brief_id TEXT, ask_id TEXT, started TEXT, queued TEXT, ended TEXT)")
    for i in range(300):
        con.execute("INSERT INTO lands VALUES (?,?,?,?,NULL,NULL,NULL,NULL,NULL)",
                    (f"bf-{i}", str(repo / ".git"), base, f"2026-01-{(i % 28) + 1:02d}T00:00Z"))
    con.commit()
    t0 = time.monotonic()
    n = ingest.fill_after_lands(con, root=tmp_path)
    took = time.monotonic() - t0
    con.commit()
    assert n >= 0
    assert took < 10, f"fill_after_lands took {took:.1f}s over 400 commits x 300 lands"
