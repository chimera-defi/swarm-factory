"""ASKS 1228 waste slice (d): one daily line of tokens/hours that led to nothing, split by cause; hand-counted fixture."""
import datetime as dt
import json
import types

import swarm.cli as cli  # noqa: F401
from swarm.addons import operator
from swarm.core import telemetry as T
from swarm.core import telemetry_ingest as ingest


def _mkdb(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return T.connect(), tmp_path


def _job(con, rid, job, ti, dur, ok=1, success=1, fc=None, landed=0, brief_type="build"):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,brief_type,queued,started,ended,dur_s,ok,success,fail_cause,
        tokens_in,tokens_out,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", job, brief_type, "2026-12-20T09:00Z", "2026-12-20T09:00Z", "2026-12-20T10:00Z",
         dur, ok, success, fc, ti, 0, landed))


def test_waste_day_matches_a_hand_count_and_lands_in_the_digest_line(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    # landed work is never waste; failed/rejected/duplicate/person/unknown are one bucket each
    _job(con, "j1", "bf-1-land", 100, 3600, landed=1)
    _job(con, "j2", "bf-2-fail", 200, 1800, ok=0, success=0)
    _job(con, "j3", "bf-3-dup", 300, 900)
    _job(con, "j4", "bf-4-drop", 400, 600)
    _job(con, "j5", "bf-5-person", 500, 1200, ok=0, success=0, fc="input_required")
    _job(con, "j6", "bf-6-unknown", 600, 1800)
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) "
                "VALUES ('bf-3-dup','r','lane/bf-3-dup-swarm','a'*40,'j3','proof','2026-12-20T10:30Z','2026-12-20T10:30Z','duplicate')")
    con.commit()
    (root / "dropped.tsv").write_text("lane/bf-4-drop-swarm\trejected: no value\t\n"
                                      "lane/bf-1-land-swarm\tlanded:" + "b" * 40 + "\t\n")
    assert ingest.fill_drop_reasons(con, root) == 1
    con.commit()
    assert con.execute("SELECT drop_reason FROM jobs WHERE job='bf-4-drop'").fetchone() == ("rejected: no value",)
    assert con.execute("SELECT drop_reason FROM jobs WHERE job='bf-1-land'").fetchone() == (None,)

    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    got = T.waste_day(con, now=now, days=1)
    assert got == {"2026-12-20": {
        "duplicate": dict(jobs=1, tokens=300, hours=0.25),
        "dropped": dict(jobs=1, tokens=400, hours=0.17),
        "failed": dict(jobs=1, tokens=200, hours=0.5),
        "person": dict(jobs=1, tokens=500, hours=0.33),
        "unknown": dict(jobs=1, tokens=600, hours=0.5),
    }}, got

    env = types.SimpleNamespace(ROOT=root, telemetry_file=lambda r: r / "telemetry.db", tele=lambda: T)
    line = operator.waste_line(now, env=env)
    assert line == ("waste 2026-12-20: 2000 tokens / 1.75 h led to nothing "
                    "(duplicate 300/0.25h, dropped 400/0.17h, failed 200/0.50h, person 500/0.33h; unknown 600/0.50h)"), line
    con.close()


def test_ok_review_and_scan_are_not_waste_but_their_failures_are(tmp_path, monkeypatch):
    con, root = _mkdb(tmp_path, monkeypatch)
    _job(con, "r1", "bf-r1", 100, 3600, brief_type="review")
    _job(con, "s1", "bf-s1", 100, 3600, brief_type="scan")
    _job(con, "r2", "bf-r2", 200, 1800, ok=0, success=0, brief_type="review")
    _job(con, "b1", "bf-b1-drop", 400, 600)
    _job(con, "b2", "bf-b2-unknown", 600, 1800)
    con.commit()
    (root / "dropped.tsv").write_text("lane/bf-b1-drop-swarm\trejected: no value\t\n")
    assert ingest.fill_drop_reasons(con, root) == 1
    con.commit()

    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    got = T.waste_day(con, now=now, days=1)
    assert got == {"2026-12-20": {
        "dropped": dict(jobs=1, tokens=400, hours=0.17),
        "failed": dict(jobs=1, tokens=200, hours=0.5),
        "unknown": dict(jobs=1, tokens=600, hours=0.5),
    }}, got
    con.close()
