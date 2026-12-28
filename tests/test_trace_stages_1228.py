"""ASKS stage slices: stage stamps per job and per ask are hand-countable in swarm trace."""
import datetime as dt
import json
import sqlite3

import swarm.cli as cli  # noqa: F401
from swarm.addons import views
from swarm.core import telemetry as T
from swarm.core import telemetry_ingest as ingest


def _mkdb(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    return con, tmp_path


def test_stage_stamps_render_a_hand_counted_stages_line(tmp_path, monkeypatch, capsys):
    con, root = _mkdb(tmp_path, monkeypatch)
    try:
        con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,git_repo,queued,started,ended,ok,ask_id,
            first_edit_ts,tests_started,tests_ended,review_job_id)
            VALUES ('b1','bf-1228-a','fw','bf-1228-a','work','build','swarm',
            '2026-12-20T10:00Z','2026-12-20T10:01Z','2026-12-20T10:20Z',1,'1228',
            '2026-12-20T10:02:30Z','2026-12-20T10:03:10Z','2026-12-20T10:04:50Z','rv-bf-1228-a')""")
        con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,git_repo,queued,started,ended,ok,ask_id)
            VALUES ('r1','rv-bf-1228-a','fw','rv-bf-1228-a','rv','review','swarm',
            '2026-12-20T10:05Z','2026-12-20T10:06Z','2026-12-20T10:07Z',1,'1228')""")
        con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome,live_ts)
            VALUES ('bf-1228-a','swarm/.git','lane/bf-1228-a-swarm','deadbeef','b1','proof',
            '2026-12-20T10:30Z','2026-12-20T10:31Z',NULL,'2026-12-20T10:40Z')""")
        con.commit()
        views.trace_view(T, "1228", root=root)
        out = capsys.readouterr().out.splitlines()
        stages = [l for l in out if l.startswith("stages:")][0]
        assert stages == ("stages: queued=10:00 started=10:01 edit=10:02 tests=10:03-10:04 review=10:06-10:07 "
                          "landed=10:30 live=10:40"), stages
        jobline = [l for l in out if l.startswith("  job=bf-1228-a")][0]
        assert "edit=10:02" in jobline and "tests=10:03-10:04" in jobline and "review=10:06-10:07" in jobline
        land = [l for l in out if l.startswith("landing:")][0]
        assert "live=10:40" in land
    finally:
        con.close()


def test_fill_review_links_matches_a_hand_count(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    try:
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok) VALUES ('b1','bf-1228-b','fw','2026-12-20T10:00Z',1)")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r1','rv-bf-1228-b','fw','2026-12-20T10:10Z',1,'1228')")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r2','rv2-bf-1228-b','fw','2026-12-20T10:20Z',1,'1228')")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r3','rv-other-1228','fw','2026-12-20T10:30Z',1,'999')")
        con.commit()
        cut = dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        assert ingest.fill_review_links(con, cut) >= 1
        got = con.execute("SELECT review_job_id FROM jobs WHERE job='bf-1228-b'").fetchone()[0]
        assert got == "rv-bf-1228-b,rv2-bf-1228-b", got
        assert con.execute("SELECT review_job_id FROM jobs WHERE job='rv-other-1228'").fetchone()[0] is None
    finally:
        con.close()


def test_backfill_stamps_reads_the_settings_record(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    try:
        (root / "out").mkdir()
        (root / "out" / "bf-1228-c.fw.json").write_text(json.dumps(
            {"job": "bf-1228-c", "started": 100.0, "first_edit_ts": "2026-12-20T10:02:30Z",
             "tests_started": "2026-12-20T10:03:10Z", "tests_ended": "2026-12-20T10:04:50Z"}))
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok) VALUES ('c1','bf-1228-c','fw','2026-12-20T10:20Z',1)")
        con.commit()
        cut = dt.datetime(2026, 12, 19, tzinfo=dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        assert ingest.backfill_stamps(con, cut) >= 1
        row = con.execute("SELECT first_edit_ts,tests_started,tests_ended FROM jobs WHERE id='c1'").fetchone()
        assert row == ("2026-12-20T10:02:30Z", "2026-12-20T10:03:10Z", "2026-12-20T10:04:50Z"), row
    finally:
        con.close()


def test_fill_live_resolves_the_common_dir_from_outside_the_checkout(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "a@b"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "a"], check=True)
    (repo / "f").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    (repo / "releases" / "rel1").mkdir(parents=True)
    (repo / "releases" / "rel1" / "VERIFIED").write_text("ok\n")
    (repo / "releases" / "LOG.tsv").write_text("2026-12-20T10:40Z\trel1\tdeploy\n")
    subprocess.run(["git", "-C", str(repo), "tag", "rel1"], check=True)
    con, _ = _mkdb(tmp_path, monkeypatch)
    try:
        con.execute("INSERT INTO lands (brief_id,repo,merge_sha,outcome,live_ts) VALUES (?,?,?,?,NULL)",
                    ("bf-1228-d", str(repo / ".git"), sha, None))
        con.commit()
        monkeypatch.chdir(tmp_path)   # ingest can run from any cwd
        assert ingest.fill_live(con, repo) == 1
        assert con.execute("SELECT live_ts FROM lands WHERE brief_id='bf-1228-d'").fetchone() == ("2026-12-20T10:40Z",)
    finally:
        con.close()
