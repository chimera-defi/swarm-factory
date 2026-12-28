"""ASKS 1228: one ask's trace is a hand-countable read over jobs, reviews, commits and landing."""
import datetime as dt
import json
import sqlite3
import types

import pytest

import swarm.cli as cli
from swarm.addons import views
from swarm.core import telemetry as T, telemetry_ingest as ingest


@pytest.fixture
def trace_db(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        yield con, tmp_path
    finally:
        con.close()


def _job(con, rid, job, *, brief_id, attempt, kind, brief_type, queued, started, ended, wait, run, tokens_in, tokens_out, cost, calls, head=None, base=None, landed=0):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,attempt_no,kind,brief_type,repo,git_repo,queued,started,ended,wait_s,dur_s,ok,success,
        tokens_in,tokens_out,cost_usd,tool_calls,base_sha,head_sha,landed,ask_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", brief_id, attempt, kind, brief_type, "worktree-name", "swarm", queued, started, ended, wait, run, 1, 1,
         tokens_in, tokens_out, cost, calls, base, head, landed, "1084"))


def test_trace_fixture_totals_match_hand_counted_values(trace_db):
    con, root = trace_db
    head = "head" * 10
    base = "base" * 10
    merge = "merge" * 8
    _job(con, "r1", "bf-1084-demo", brief_id="bf-1084-demo", attempt=1, kind="work", brief_type="build",
         queued="2026-12-20T10:00Z", started="2026-12-20T10:01Z", ended="2026-12-20T10:03Z",
         wait=60, run=120, tokens_in=800, tokens_out=200, cost=0.010, calls=5, base=base, head=head, landed=1)
    _job(con, "r2", "bf-1084-demo-retry", brief_id="bf-1084-demo", attempt=2, kind="work", brief_type="build",
         queued="2026-12-20T10:04Z", started="2026-12-20T10:04Z", ended="2026-12-20T10:06Z",
         wait=20, run=70, tokens_in=100, tokens_out=50, cost=0.002, calls=1, base=base, head=head)
    _job(con, "r3", "rv-bf-1084-demo", brief_id="rv-bf-1084-demo", attempt=1, kind="rv", brief_type="review",
         queued="2026-12-20T10:07Z", started="2026-12-20T10:08Z", ended="2026-12-20T10:09Z",
         wait=15, run=90, tokens_in=40, tokens_out=10, cost=0.002, calls=2)
    _job(con, "r4", "fx-1084-note", brief_id="fx-1084-note", attempt=1, kind="work", brief_type="scan",
         queued="2026-12-20T10:10Z", started="2026-12-20T10:11Z", ended="2026-12-20T10:12Z",
         wait=10, run=30, tokens_in=60, tokens_out=20, cost=0.003, calls=1)
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        ("bf-1084-demo", "/repo/swarm/.git", "lane/bf-1084-demo-swarm", merge, "r1", "proof", "2026-12-20T10:30Z", "2026-12-20T10:31Z", None))
    (root / "out").mkdir()
    (root / "out" / "rv-bf-1084-demo.fw.log").write_text("review output\nVERDICT: land\n")
    con.commit()

    data = views.trace_data(con, 1084, root=root)
    assert data["totals"] == {
        "attempts": 4, "briefs": 2,
        "tokens": 1280, "tokens_unknown": 0, "tokens_est": None,
        "cost_usd": pytest.approx(0.017), "cost_unknown": 0,
        "tool_calls": 9, "tool_calls_unknown": 0,
        "queue_s": 105, "queue_unknown": 0, "run_s": 310, "run_unknown": 0, "landed": 1,
    }
    assert [c["head_sha"] for c in data["commits"]] == [head], "the retry's identical tip is counted once"
    assert data["landing"][0]["state"] == "landed" and data["landing"][1]["state"] == "not landed"
    assert data["join"] == {"ask_id": "jobs.ask_id", "job": "jobs.job"}
    assert {r["job"]: r["ask_id"] for r in data["jobs"]} == {r["job"]: "1084" for r in data["jobs"]}

    lines = views.render_trace(data).splitlines()
    assert lines[:2] == [
        "ask 1084: 4 attempts, 2 briefs (2 build, 1 review, 1 scan); repo swarm; landed 1/2",
        "totals: tokens=1280 cost=$0.017 tool_calls=9 queue_sum=105s run_sum=310s",
    ]
    assert lines[3] == "  job=bf-1084-demo lane=fw type=build#1 result=ok wait=60s run=120s tokens=1000 cost=$0.01 calls=5 head=headheadhe"
    assert lines[4] == "  job=bf-1084-demo-retry lane=fw type=build#2 result=ok wait=20s run=70s tokens=150 cost=$0.002 calls=1 head=headheadhe"
    assert lines[5] == "  job=rv-bf-1084-demo lane=fw type=review#1 result=ok wait=15s run=90s tokens=50 cost=$0.002 calls=2 head=- verdict=land"
    assert lines[6] == "  job=fx-1084-note lane=fw type=scan#1 result=ok wait=10s run=30s tokens=80 cost=$0.003 calls=1 head=-"
    assert lines[7] == "commits: headheadhe(bf-1084-demo)"
    assert lines[8] == "landing: bf-1084-demo landed mergemerge at 2026-12-20T10:30Z, fx-1084-note not landed"
    assert len(lines) <= 20


def test_ingest_records_the_ask_id_on_a_new_job(trace_db):
    con, root = trace_db
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir(exist_ok=True)
    (root / "done" / "bf-1084-new.md").write_text("cwd: /tmp/repo\nlane: fw\ncampaign: ASKS 1084\nDo the thing.\n")
    (root / "out" / "bf-1084-new.fw.log").write_text("ok\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-20T11:00Z\tfw\tbf-1084-new\tstart",
        "2026-12-20T11:05Z\tfw\tbf-1084-new\tok\tcommits=1 sha=abc\t300s\tbf-1084-new.fw.log",
    ]) + "\n")
    lanes = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 1}}
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    assert T.ingest(now, lanes, db=root / "missing-opencode.db") == 1
    assert con.execute("SELECT ask_id FROM jobs WHERE job='bf-1084-new'").fetchone() == ("1084",)


def test_outcome_uses_a_bf_job_id_even_when_the_brief_is_gone(trace_db):
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(minutes=5)
    row = ingest.outcome("bf-1084-gone", "fw", "ok", "commits=1 sha=abc", now, start, set())
    assert row["ask_id"] == "1084"


def test_outcome_reads_the_base_brief_when_a_continuation_file_is_gone(trace_db):
    _con, root = trace_db
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "bf-1084-example.md").write_text("cwd: /tmp/repo\nlane: fw\ncampaign: ASKS 900\nDo it.\n")
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    row = ingest.outcome("bf-1084-example-cont", "fw", "ok", "commits=1 sha=abc", now, now - dt.timedelta(minutes=5), set())
    assert row["ask_id"] == "900"


def test_review_verdict_never_crosses_lanes(trace_db):
    _con, root = trace_db
    (root / "out").mkdir(exist_ok=True)
    (root / "out" / "rv-demo.fw.log").write_text("VERDICT: land\n")
    assert views._trace_verdict(root, "rv-demo", "fw") == "land"
    assert views._trace_verdict(root, "rv-demo", "ds") is None


def test_outcome_reads_a_parked_brief_before_using_the_job_id(trace_db):
    _con, root = trace_db
    (root / "queue-parked").mkdir(exist_ok=True)
    (root / "queue-parked" / "bf-1084-parked.md").write_text("cwd: /tmp/repo\nlane: fw\ncampaign: ASKS 900\nDo it.\n")
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    row = ingest.outcome("bf-1084-parked", "fw", "ok", "commits=1 sha=abc", now, now - dt.timedelta(minutes=5), set())
    assert row["ask_id"] == "900"


def test_fill_trace_backfills_ask_from_a_surviving_brief_and_inherits_reviews(trace_db):
    con, root = trace_db
    (root / "queue-merged").mkdir()
    (root / "queue-merged" / "fx-demo.md").write_text("cwd: /tmp/repo\nlane: fw\n\nASKS 1084: do the thing.\n")
    rows = (("old-build", "fx-demo", "2026-12-20T10:00Z"), ("old-review", "rv-fx-demo", "2026-12-20T10:20Z"),
            ("old-review2", "rv2-fx-demo", "2026-12-20T10:25Z"), ("old-nodiff", "rv-fx-demo-nodiff", "2026-12-20T10:30Z"),
            ("old-nodiff-cont", "rv-fx-demo-nodiff-cont", "2026-12-20T10:35Z"),
            ("old-round", "rv-fx-demo-r2", "2026-12-20T10:40Z"), ("old-again", "rv-fx-demo-nodiff-again2", "2026-12-20T10:45Z"))
    for rid, job, ended in rows:
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok) VALUES (?,?,?,?,?,?,1)", (rid, job, "fw", "rv" if job.startswith("rv") else "work", "review" if job.startswith("rv") else "build", ended))
    con.commit()

    assert ingest._fill_trace(con, now=dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc), days=7) >= 2
    got = dict(con.execute("SELECT job, ask_id FROM jobs").fetchall())
    assert got == {"fx-demo": "1084", "rv-fx-demo": "1084", "rv2-fx-demo": "1084", "rv-fx-demo-nodiff": "1084", "rv-fx-demo-nodiff-cont": "1084", "rv-fx-demo-r2": "1084", "rv-fx-demo-nodiff-again2": "1084"}


def test_migration_backfills_surviving_briefs_and_review_targets(tmp_path, monkeypatch, capsys):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "queue-merged").mkdir()
    (tmp_path / "queue-merged" / "fx-demo.md").write_text("cwd: /tmp/repo\nlane: fw\n\nASKS 1084: do the thing.\n")
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, ended TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?)", [
        ("old-build", "fx-demo", "2026-12-20T10:00Z"),
        ("old-review", "rv-fx-demo", "2026-12-20T10:20Z"),
        ("old-nodiff-review", "rv-fx-demo-nodiff", "2026-12-20T10:25Z"),
        ("old-round-review", "rv-fx-demo-r2", "2026-12-20T10:30Z"),
        ("old-again-review", "rv-fx-demo-nodiff-again2", "2026-12-20T10:35Z"),
    ])
    con.execute("PRAGMA user_version=30")
    con.commit(); con.close()

    con = T.connect()
    try:
        assert dict(con.execute("SELECT job, ask_id FROM jobs").fetchall()) == {"fx-demo": "1084", "rv-fx-demo": "1084", "rv-fx-demo-nodiff": "1084", "rv-fx-demo-r2": "1084", "rv-fx-demo-nodiff-again2": "1084"}
    finally:
        con.close()
    views.trace_view(T, "1084", root=tmp_path)
    out = capsys.readouterr().out
    assert "ask 1084: 5 attempts, 1 briefs" in out
    assert "result=fail" not in out and "result=unknown" in out


def test_batch_review_never_takes_one_member_ask(trace_db):
    con, root = trace_db
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "rvb-batch.md").write_text("cwd: /tmp/repo\nlane: fw\n\n## rv-one\nASKS 1084\n## rv-two\nASKS 900\n")
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok) VALUES ('batch','rvb-batch','fw','rv','review','2026-12-20T10:00Z',1)")
    con.commit()
    ingest._fill_trace(con, now=dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc), days=7)
    assert con.execute("SELECT ask_id FROM jobs WHERE job='rvb-batch'").fetchone() == (None,)


def test_ask_id_extraction_prefers_an_explicit_numeric_campaign():
    assert ingest.ask_id_of("x", "campaign: ASKS 900\n\nASKS 103: text\n") == "900"
    assert ingest.ask_id_of("bf-912-a", "no mention here") == "912"
    assert ingest.ask_id_of("x", "see ASKS 103 now") == "103"
    assert ingest.ask_id_of("x", "campaign: not-an-ask\nsee ASKS 103") == "103"
    assert ingest.ask_id_of("bf-1084-example", "Body example, not a header:\ncampaign: 999") == "1084"
    assert ingest.ask_id_of("x", "ask 2 questions; asks 30 users") == ""


def test_cmd_trace_prints_the_store_row(trace_db, capsys):
    con, _root = trace_db
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,attempt_no,kind,brief_type,git_repo,queued,started,ended,wait_s,dur_s,ok,success,
        tokens_in,tokens_out,cost_usd,tool_calls,ask_id) VALUES ('r1','bf-1084-demo','fw','bf-1084-demo',1,'work','build','swarm',
        '2026-12-20T10:00Z','2026-12-20T10:01Z','2026-12-20T10:02Z',30,60,1,1,10,5,0.001,2,'1084')""")
    con.commit()
    cli.cmd_trace(types.SimpleNamespace(id="ASKS 1084", json=False))
    out = capsys.readouterr().out
    assert out.splitlines()[:2] == [
        "ask 1084: 1 attempts, 1 briefs (1 build); repo swarm; landed 0/1",
        "totals: tokens=15 cost=$0.001 tool_calls=2 queue_sum=30s run_sum=60s",
    ]


def test_duplicate_and_no_change_lands_rows_do_not_count_as_landed(trace_db):
    con, root = trace_db
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,queued,started,ended,wait_s,dur_s,ok,ask_id)
        VALUES ('dup1','bf-1084-dup','fw','bf-1084-dup','work','build','2026-12-20T10:00Z','2026-12-20T10:01Z','2026-12-20T10:02Z',5,60,1,'1084')""")
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES ('bf-1084-dup','swarm','lane/bf-1084-dup-swarm','abcdef','dup1','proof','2026-12-20T11:00Z','2026-12-20T11:00Z','duplicate')""")
    con.commit()
    data = views.trace_data(con, 1084, root=root)
    assert data["landing"] == [{"brief_id": "bf-1084-dup", "state": "not landed (duplicate)", "merge_sha": "abcdef", "ts": "2026-12-20T11:00Z", "branch": "lane/bf-1084-dup-swarm", "repo": ""}]
    assert data["totals"]["landed"] == 0


def test_trace_rejects_a_non_ask_id(trace_db):
    con, _root = trace_db
    with pytest.raises(ValueError, match="not an ASKS id"):
        views.trace_data(con, "not-an-ask")


def test_trace_schema_has_the_indexed_join_column(trace_db):
    con, _root = trace_db
    assert "ask_id" in {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    assert ("jobs_ask",) in con.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='jobs_ask'").fetchall()
