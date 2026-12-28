"""ASKS 1228 slice (b): after landing outcomes on lands and cost/tokens per held result in swarm trace."""
import json
import subprocess

import swarm.cli as cli  # noqa: F401
from swarm.addons import views
from swarm.core import telemetry as T
from swarm.core import telemetry_ingest as ingest


def _mkdb(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return T.connect(), tmp_path


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _job(con, rid, job, brief, ask, started, ended, ti, to, cost, ok=1):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,brief_type,repo,git_repo,queued,started,ended,ok,success,
        tokens_in,tokens_out,cost_usd,ask_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", brief, "build", "swarm", "swarm", started, started, ended, ok, ok, ti, to, cost, str(ask)))


def test_after_landing_outcomes_and_held_cost_tokens_match_a_hand_count(tmp_path, monkeypatch, capsys):
    con, root = _mkdb(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@localhost")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "lane/bf-101-a-swarm")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "a")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "lane/bf-101-a-swarm", "-m", "merge a")
    merge_a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "revert", "-m", "1", "--no-edit", "HEAD")
    revert_a = _git(repo, "rev-parse", "HEAD")
    gdir = str(repo / ".git")
    try:
        _job(con, "a1", "bf-101-a", "bf-101-a", 101, "2026-12-20T10:00Z", "2026-12-20T10:05Z", 20, 10, 0.01)
        _job(con, "b1", "bf-202-b", "bf-202-b", 202, "2026-12-20T10:40Z", "2026-12-20T11:00Z", 30, 20, 0.02)
        _job(con, "f1", "bf-202-b-fix", "bf-202-b-fix", 202, "2026-12-20T11:10Z", "2026-12-20T11:30Z", 5, 5, 0.005)
        _job(con, "c1", "bf-303-c", "bf-303-c", 303, "2026-12-20T11:40Z", "2026-12-20T12:00Z", 50, 20, 0.03)
        _job(con, "c2", "bf-303-c-again", "bf-303-c-again", 303, "2026-12-20T12:20Z", "2026-12-20T12:25Z", 3, 2, 0.001, ok=0)
        _job(con, "o1", "bf-404-old", "bf-404-old", 404, "2026-12-20T12:40Z", "2026-12-20T13:00Z", 10, 5, 0.01)
        _job(con, "o2", "bf-404-old-fix", "bf-404-old-fix", 404, "2026-12-28T13:10Z", "2026-12-28T13:30Z", 6, 4, 0.01)
        for brief, sha, ts, rid in (("bf-101-a", merge_a, "2026-12-20T10:30Z", "a1"),
                                    ("bf-202-b", "b" * 40, "2026-12-20T11:00Z", "b1"),
                                    ("bf-202-b-fix", "f" * 40, "2026-12-20T11:30Z", "f1"),
                                    ("bf-303-c", "c" * 40, "2026-12-20T12:00Z", "c1"),
                                    ("bf-404-old", "d" * 40, "2026-12-20T13:00Z", "o1"),
                                    ("bf-404-old-fix", "e" * 40, "2026-12-28T13:40Z", "o2")):
            con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts)
                VALUES (?,?,?,?,?,'proof',?,?)""", (brief, gdir, f"lane/{rid}-swarm", sha, rid, ts, ts))
        con.commit()
        assert ingest.fill_after_lands(con, root) == 4
        got = {r[0]: r[1:] for r in con.execute("""SELECT brief_id, reverted_sha, repaired_brief, repaired_ts, asked_again_ts
            FROM lands ORDER BY brief_id""").fetchall()}
        assert got == {
            "bf-101-a": (revert_a, None, None, None),
            "bf-202-b": (None, "bf-202-b-fix", "2026-12-20T11:30Z", "2026-12-20T11:10Z"),
            "bf-202-b-fix": (None, None, None, None),
            "bf-303-c": (None, None, None, "2026-12-20T12:20Z"),
            "bf-404-old": (None, None, None, "2026-12-28T13:10Z"),
            "bf-404-old-fix": (None, None, None, None),
        }

        views.trace_view(T, "101", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert f"bf-101-a landed {merge_a[:10]}" in land and f"reverted={revert_a[:10]}" in land and "cost=" not in land, land

        views.trace_view(T, "202", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert land == ("landing: bf-202-b landed bbbbbbbbbb at 2026-12-20T11:00Z cost=$0.02 tokens=50 repaired=bf-202-b-fix@12-20T11:30 "
                        "asked_again=12-20T11:10, bf-202-b-fix landed ffffffffff at 2026-12-20T11:30Z cost=$0.005 tokens=10"), land

        views.trace_view(T, "303", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert land == ("landing: bf-303-c landed cccccccccc at 2026-12-20T12:00Z cost=$0.03 tokens=70 asked_again=12-20T12:20, "
                        "bf-303-c-again not landed"), land

        views.trace_view(T, "404", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert "bf-404-old landed dddddddddd at 2026-12-20T13:00Z cost=$0.01 tokens=15 asked_again=12-28T13:10" in land, land
        assert "repaired=" not in land, land
    finally:
        con.close()
