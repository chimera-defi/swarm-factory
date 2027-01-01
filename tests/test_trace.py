# merged from test_trace_1228.py
"""one ask's trace is a hand-countable read over jobs, reviews, commits and landing."""
import datetime as dt
import hashlib
import json
import sqlite3
import types

import pytest

import swarm.cli as cli
from swarm.addons import views
from swarm.core import config as routing
from swarm.core import prompt as P
from swarm.core import telemetry as T, telemetry_ingest as ingest


from fixtures_trace import trace_db


def _job(con, rid, job, *, brief_id, attempt, kind, brief_type, queued, started, ended, wait, run, tokens_in, tokens_out, cost, calls, head=None, base=None, landed=0, cache=None):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,attempt_no,kind,brief_type,repo,git_repo,queued,started,ended,wait_s,dur_s,ok,success,
        tokens_in,tokens_out,cost_usd,tool_calls,base_sha,head_sha,landed,ask_id,tok_cache_read)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", brief_id, attempt, kind, brief_type, "worktree-name", "swarm", queued, started, ended, wait, run, 1, 1,
         tokens_in, tokens_out, cost, calls, base, head, landed, "1084", cache))


def test_trace_fixture_totals_match_hand_counted_values(trace_db):
    con, root = trace_db
    head = "head" * 10
    base = "base" * 10
    merge = "merge" * 8
    _job(con, "r1", "bf-1084-demo", brief_id="bf-1084-demo", attempt=1, kind="work", brief_type="build",
         queued="2026-12-20T10:00Z", started="2026-12-20T10:01Z", ended="2026-12-20T10:03Z",
         wait=60, run=120, tokens_in=800, tokens_out=200, cost=0.010, calls=5, base=base, head=head, landed=1, cache=5000)
    _job(con, "r2", "bf-1084-demo-retry", brief_id="bf-1084-demo", attempt=2, kind="work", brief_type="build",
         queued="2026-12-20T10:04Z", started="2026-12-20T10:04Z", ended="2026-12-20T10:06Z",
         wait=20, run=70, tokens_in=100, tokens_out=50, cost=0.002, calls=1, base=base, head=head, cache=300)
    _job(con, "r3", "rv-bf-1084-demo", brief_id="rv-bf-1084-demo", attempt=1, kind="rv", brief_type="review",
         queued="2026-12-20T10:07Z", started="2026-12-20T10:08Z", ended="2026-12-20T10:09Z",
         wait=15, run=90, tokens_in=40, tokens_out=10, cost=0.002, calls=2, cache=12000)
    _job(con, "r4", "fx-1084-note", brief_id="fx-1084-note", attempt=1, kind="work", brief_type="scan",
         queued="2026-12-20T10:10Z", started="2026-12-20T10:11Z", ended="2026-12-20T10:12Z",
         wait=10, run=30, tokens_in=60, tokens_out=20, cost=0.003, calls=1, cache=250)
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
        "cache_tokens": 17550, "cache_unknown": 0,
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
        "totals: tokens=1280 cache=17550 cost=$0.017 tool_calls=9 queue_sum=105s run_sum=310s",
    ]
    assert lines[3] == "  job=bf-1084-demo lane=fw type=build#1 result=ok wait=60s run=120s tokens=1000 cache=5000 cost=$0.01 calls=5 head=headheadhe"
    assert lines[4] == "  job=bf-1084-demo-retry lane=fw type=build#2 result=ok wait=20s run=70s tokens=150 cache=300 cost=$0.002 calls=1 head=headheadhe"
    assert lines[5] == "  job=rv-bf-1084-demo lane=fw type=review#1 result=ok wait=15s run=90s tokens=50 cache=12000 cost=$0.002 calls=2 head=- verdict=land"
    assert lines[6] == "  job=fx-1084-note lane=fw type=scan#1 result=ok wait=10s run=30s tokens=80 cache=250 cost=$0.003 calls=1 head=-"
    assert lines[7] == "commits: headheadhe(bf-1084-demo)"
    assert lines[8] == "landing: bf-1084-demo landed mergemerge at 2026-12-20T10:30Z cost=$0.014 tokens=1200, fx-1084-note not landed"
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
        tokens_in,tokens_out,cost_usd,tool_calls,ask_id,tok_cache_read) VALUES ('r1','bf-1084-demo','fw','bf-1084-demo',1,'work','build','swarm',
        '2026-12-20T10:00Z','2026-12-20T10:01Z','2026-12-20T10:02Z',30,60,1,1,10,5,0.001,2,'1084',300)""")
    con.commit()
    cli.cmd_trace(types.SimpleNamespace(id="ASKS 1084", json=False))
    out = capsys.readouterr().out
    assert out.splitlines()[:2] == [
        "ask 1084: 1 attempts, 1 briefs (1 build); repo swarm; landed 0/1",
        "totals: tokens=15 cache=300 cost=$0.001 tool_calls=2 queue_sum=30s run_sum=60s",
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


def test_ingest_records_a_stopped_attempt_so_the_trace_shows_it(trace_db):
    con, root = trace_db
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir(exist_ok=True)
    (root / "done" / "bf-1084-stop.md").write_text("cwd: /tmp/repo\nlane: fw\ncampaign: ASKS 1084\nDo the thing.\n")
    (root / "out" / "bf-1084-stop.fw.log").write_text("work in progress\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-20T11:00Z\tfw\tbf-1084-stop\tstart",
        "2026-12-20T11:03Z\tfw\tbf-1084-stop\tstopped\tcont queued\tsaved: commits=1 age=178s\t180s\tbf-1084-stop.fw.log",
    ]) + "\n")
    lanes = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 1}}
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    assert T.ingest(now, lanes, db=root / "missing-opencode.db") == 1
    row = con.execute("SELECT job, lane, ok, fail_cause, ask_id FROM jobs WHERE job='bf-1084-stop'").fetchone()
    assert row == ("bf-1084-stop", "fw", 0, "restart_stopped", "1084")
    data = views.trace_data(con, 1084, root=root)
    assert [r["job"] for r in data["jobs"]] == ["bf-1084-stop"]


def test_migration_adds_nullable_routing_and_prompt_versions(tmp_path, monkeypatch):
    routing_path = tmp_path / "routing.json"
    routing_path.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing_path)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = sqlite3.connect(tmp_path / "telemetry.db")
    con.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, job TEXT, lane TEXT, repo TEXT)")
    con.execute("INSERT INTO jobs (id, job, lane, repo) VALUES ('old-1','old-1','fw','wt')")
    con.execute("PRAGMA user_version=31")
    con.commit(); con.close()
    con = T.connect()
    try:
        assert con.execute("PRAGMA user_version").fetchone() == (len(T.MIGRATIONS),)
        cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
        assert {"routing_version", "prompt_version"} <= cols
        assert con.execute("SELECT routing_version, prompt_version FROM jobs WHERE id='old-1'").fetchone() == (None, None)
    finally:
        con.close()


def test_config_and_frame_versions_match_hand_hashes(tmp_path, monkeypatch):
    raw = b'{"lanes": {"fw": {"model": "fireworks/x"}}}'
    rp = tmp_path / "routing.json"
    rp.write_bytes(raw)
    assert routing.version(rp) == hashlib.sha256(raw).hexdigest()
    frame = {"build": {"name": "hand-frame", "version": 2, "head": "HEAD", "tail": "TAIL"}}
    monkeypatch.setattr(P, "conf", lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": frame, "templates": {}})
    out, name, version = P.wrap_version("job-1", "Do it.", "build", "fw")
    blob = json.dumps(["HEAD", "TAIL"], ensure_ascii=False, separators=(",", ":")).encode()
    assert name == "hand-frame@2" and out.startswith("HEAD\n\nDo it.") and out.endswith("TAIL\n")
    assert version == "hand-frame@2:" + hashlib.sha256(blob).hexdigest()
    assert P.wrap_version("job-1", "Do it.", "build", "fw", opts={"frame": "none"}) == ("Do it.", None, None)


def test_trace_fixture_prompt_and_routing_versions_match_hand_count(trace_db, capsys):
    con, root = trace_db
    _job(con, "r1", "bf-1084-one", brief_id="bf-1084-one", attempt=1, kind="work", brief_type="build",
         queued="2026-12-20T10:00Z", started="2026-12-20T10:01Z", ended="2026-12-20T10:02Z",
         wait=30, run=60, tokens_in=10, tokens_out=5, cost=0.001, calls=1, cache=300)
    _job(con, "r2", "bf-1084-two", brief_id="bf-1084-two", attempt=1, kind="work", brief_type="build",
         queued="2026-12-20T10:03Z", started="2026-12-20T10:04Z", ended="2026-12-20T10:05Z",
         wait=20, run=40, tokens_in=20, tokens_out=10, cost=0.002, calls=2, cache=500)
    _job(con, "r3", "bf-1084-three", brief_id="bf-1084-three", attempt=1, kind="work", brief_type="build",
         queued="2026-12-20T10:06Z", started="2026-12-20T10:07Z", ended="2026-12-20T10:08Z",
         wait=10, run=20, tokens_in=30, tokens_out=15, cost=0.003, calls=3, cache=700)
    routing_sha = "a" * 64
    prompt_ver = "build-frame@1:" + "b" * 64
    con.execute("UPDATE jobs SET routing_version=?, prompt_version=? WHERE id='r1'", (routing_sha, prompt_ver))
    con.execute("UPDATE jobs SET routing_version=? WHERE id='r2'", (routing_sha,))
    con.commit()

    views.trace_view(T, "1084", root=root, as_json=True)
    data = json.loads(capsys.readouterr().out)
    rows = {r["id"]: (r["routing_version"], r["prompt_version"]) for r in data["jobs"]}
    assert rows == {"r1": (routing_sha, prompt_ver), "r2": (routing_sha, None), "r3": (None, None)}
    assert sum(1 for r in data["jobs"] if r["routing_version"]) == 2
    assert sum(1 for r in data["jobs"] if r["prompt_version"]) == 1
    assert data["totals"]["attempts"] == 3 and data["totals"]["cache_tokens"] == 1500


def test_fill_carries_routing_and_prompt_versions_from_settings_to_jobs(tmp_path, monkeypatch):
    routing_path = tmp_path / "routing.json"
    routing_path.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing_path)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        con.execute("INSERT INTO jobs (id, job, lane) VALUES ('j1', 'j1', 'fw')")
        rec = {"routing_version": "a" * 64, "prompt_version": "build-frame@2:" + "c" * 64}
        ingest.fill(con, {"fw": {"model": "fireworks/x"}}, ids=("j1",), rec=rec)
        assert con.execute("SELECT routing_version, prompt_version FROM jobs WHERE id='j1'").fetchone() == (rec["routing_version"], rec["prompt_version"])
    finally:
        con.close()


def test_write_settings_records_routing_and_prompt_versions_at_job_start(tmp_path, monkeypatch):
    from swarm.core import pools, worker
    raw = b'{"lanes": {"fw": {"model": "fireworks/x"}}}'
    rp = tmp_path / "routing.json"
    rp.write_bytes(raw)
    monkeypatch.setattr(worker, "OUT", tmp_path, raising=False)
    monkeypatch.setattr(worker._config, "PATH", rp)
    monkeypatch.setattr(worker, "_run", types.SimpleNamespace(window_of=lambda L, now: {"price_mult": 1.0}, telemetry=object()))
    monkeypatch.setattr(pools, "R", {"lanes": {"fw": {"model": "fireworks/x"}}})
    monkeypatch.setattr(pools, "eff_cap", lambda lane: 1)
    monkeypatch.setattr(pools, "active", {"fw": 0})
    monkeypatch.setattr(pools, "boost_of", lambda L, now: None)
    task = {"id": "bf-1084-start", "opts": {}, "prompt_version": "build-frame@1:" + "d" * 64, "t_start": 100.0}
    worker.write_settings("fw", task, "fireworks/x", None, "local")
    rec = json.loads((tmp_path / "bf-1084-start.fw.json").read_text())
    first_sha = hashlib.sha256(raw).hexdigest()
    assert rec["routing_version"] == first_sha
    assert rec["prompt_version"] == task["prompt_version"]
    rp.write_bytes(b'{"lanes": {"fw": {"model": "fireworks/y"}}}')
    held = {"id": "bf-1084-held", "opts": {}, "routing_version": first_sha, "t_start": 100.0}
    worker.write_settings("fw", held, "fireworks/x", None, "local")
    assert json.loads((tmp_path / "bf-1084-held.fw.json").read_text())["routing_version"] == first_sha

# merged from test_trace_after_1228.py
"""(b): after landing outcomes on lands and cost/tokens per held result in swarm trace."""
import subprocess

from swarm.addons import views as _traceafter1228_views
from swarm.core import telemetry as _traceafter1228_T
from swarm.core import telemetry_ingest as _traceafter1228_ingest

from fixtures_trace import mkdb as _mkdb


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _traceafter1228_job(con, rid, job, brief, ask, started, ended, ti, to, cost, ok=1):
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
        _traceafter1228_job(con, "a1", "bf-101-a", "bf-101-a", 101, "2026-12-20T10:00Z", "2026-12-20T10:05Z", 20, 10, 0.01)
        _traceafter1228_job(con, "b1", "bf-202-b", "bf-202-b", 202, "2026-12-20T10:40Z", "2026-12-20T11:00Z", 30, 20, 0.02)
        _traceafter1228_job(con, "f1", "bf-202-b-fix", "bf-202-b-fix", 202, "2026-12-20T11:10Z", "2026-12-20T11:30Z", 5, 5, 0.005)
        _traceafter1228_job(con, "c1", "bf-303-c", "bf-303-c", 303, "2026-12-20T11:40Z", "2026-12-20T12:00Z", 50, 20, 0.03)
        _traceafter1228_job(con, "c2", "bf-303-c-again", "bf-303-c-again", 303, "2026-12-20T12:20Z", "2026-12-20T12:25Z", 3, 2, 0.001, ok=0)
        _traceafter1228_job(con, "o1", "bf-404-old", "bf-404-old", 404, "2026-12-20T12:40Z", "2026-12-20T13:00Z", 10, 5, 0.01)
        _traceafter1228_job(con, "o2", "bf-404-old-fix", "bf-404-old-fix", 404, "2026-12-28T13:10Z", "2026-12-28T13:30Z", 6, 4, 0.01)
        for brief, sha, ts, rid in (("bf-101-a", merge_a, "2026-12-20T10:30Z", "a1"),
                                    ("bf-202-b", "b" * 40, "2026-12-20T11:00Z", "b1"),
                                    ("bf-202-b-fix", "f" * 40, "2026-12-20T11:30Z", "f1"),
                                    ("bf-303-c", "c" * 40, "2026-12-20T12:00Z", "c1"),
                                    ("bf-404-old", "d" * 40, "2026-12-20T13:00Z", "o1"),
                                    ("bf-404-old-fix", "e" * 40, "2026-12-28T13:40Z", "o2")):
            con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts)
                VALUES (?,?,?,?,?,'proof',?,?)""", (brief, gdir, f"lane/{rid}-swarm", sha, rid, ts, ts))
        con.commit()
        assert _traceafter1228_ingest.fill_after_lands(con, root) == 4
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

        _traceafter1228_views.trace_view(_traceafter1228_T, "101", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert f"bf-101-a landed {merge_a[:10]}" in land and f"reverted={revert_a[:10]}" in land and "cost=" not in land, land

        _traceafter1228_views.trace_view(_traceafter1228_T, "202", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert land == ("landing: bf-202-b landed bbbbbbbbbb at 2026-12-20T11:00Z cost=$0.02 tokens=50 repaired=bf-202-b-fix@12-20T11:30 "
                        "asked_again=12-20T11:10, bf-202-b-fix landed ffffffffff at 2026-12-20T11:30Z cost=$0.005 tokens=10"), land

        _traceafter1228_views.trace_view(_traceafter1228_T, "303", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert land == ("landing: bf-303-c landed cccccccccc at 2026-12-20T12:00Z cost=$0.03 tokens=70 asked_again=12-20T12:20, "
                        "bf-303-c-again not landed"), land

        _traceafter1228_views.trace_view(_traceafter1228_T, "404", root=root)
        land = [l for l in capsys.readouterr().out.splitlines() if l.startswith("landing:")][0]
        assert "bf-404-old landed dddddddddd at 2026-12-20T13:00Z cost=$0.01 tokens=15 asked_again=12-28T13:10" in land, land
        assert "repaired=" not in land, land
    finally:
        con.close()

# merged from test_trace_count_1228.py
"""trace count: merge-train replays inherit the ask they replay, and a landed replay credits the briefs whose work it contains."""
import datetime as _tracecount1228_dt
import sqlite3 as _tracecount1228_sqlite3

from swarm.addons import views as _tracecount1228_views
from swarm.core import telemetry as _tracecount1228_T, telemetry_ingest as _tracecount1228_ingest

from fixtures_trace import trace_db as _tracecount1228_trace_db


def _tracecount1228_job(con, rid, job, *, brief_id, ended, ask=None, head=None, base=None, landed=0, kind="work", brief_type="build"):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,ended,ok,success,head_sha,base_sha,landed,ask_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", brief_id, kind, brief_type, ended, 1, 1, head, base, landed, ask))


def test_replay_jobs_inherit_the_ask_of_the_brief_they_replay(_tracecount1228_trace_db):
    con, root = _tracecount1228_trace_db
    _tracecount1228_job(con, "o1", "bf-demo-1228", brief_id="bf-demo-1228", ended="2026-12-27T10:00Z", ask="1085")
    _tracecount1228_job(con, "r1", "rb-swarm-bf-demo-1228", brief_id="rb-swarm-bf-demo-1228", ended="2026-12-27T11:00Z")
    _tracecount1228_job(con, "v1", "rv-rb-swarm-bf-demo-1228", brief_id="rv-rb-swarm-bf-demo-1228", ended="2026-12-27T12:00Z", kind="rv", brief_type="review")
    con.commit()
    _tracecount1228_ingest._fill_trace(con, now=_tracecount1228_dt.datetime(2026, 12, 28, 12, tzinfo=_tracecount1228_dt.timezone.utc), days=7)
    got = dict(con.execute("SELECT job, ask_id FROM jobs").fetchall())
    assert got["rb-swarm-bf-demo-1228"] == "1085"
    assert got["rv-rb-swarm-bf-demo-1228"] == "1085"


def test_replay_inherit_fills_existing_null_rows_outside_the_text(_tracecount1228_trace_db):
    con, root = _tracecount1228_trace_db
    _tracecount1228_job(con, "o1", "bf-old-1228", brief_id="bf-old-1228", ended="2026-12-20T10:00Z", ask="1085")
    _tracecount1228_job(con, "r1", "rb-swarm-bf-old-1228", brief_id="rb-swarm-bf-old-1228", ended="2026-12-21T10:00Z")
    con.commit()
    _tracecount1228_ingest._fill_trace(con, now=_tracecount1228_dt.datetime(2026, 12, 28, 12, tzinfo=_tracecount1228_dt.timezone.utc), days=400)
    assert con.execute("SELECT ask_id FROM jobs WHERE job='rb-swarm-bf-old-1228'").fetchone()[0] == "1085"


def test_a_landed_replay_named_after_a_brief_credits_it(_tracecount1228_trace_db, tmp_path):
    con, root = _tracecount1228_trace_db
    merge = "feed" * 8
    _tracecount1228_job(con, "o1", "bf-demo-1228", brief_id="bf-demo-1228", ended="2026-12-27T10:00Z", ask="1085", head="abcd" * 10, base="aaaa" * 10)
    _tracecount1228_job(con, "r1", "rb-swarm-bf-demo-1228", brief_id="rb-swarm-bf-demo-1228", ended="2026-12-27T11:00Z", ask="1085")
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                ("rb-swarm-bf-demo-1228", "/repo/swarm/.git", "lane/rb-swarm-bf-demo-1228-swarm", merge, "r1", "proof", "2026-12-27T12:00Z", "2026-12-27T12:01Z", None))
    con.commit()
    data = _tracecount1228_views.trace_data(con, 1085, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-demo-1228")
    assert row["state"] == "landed" and row["merge_sha"] == merge
    assert data["totals"]["landed"] >= 1


def test_a_landed_replay_whose_brief_names_the_brief_credits_it(_tracecount1228_trace_db, tmp_path):
    con, root = _tracecount1228_trace_db
    merge = "cafe" * 8
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "rb-swarm-held-1228.md").write_text("Replay the held stack (bf-slice-a-1228, bf-slice-b-1228) onto main as one commit.\n")
    for b in ("bf-slice-a-1228", "bf-slice-b-1228"):
        _tracecount1228_job(con, "j-" + b, b, brief_id=b, ended="2026-12-27T10:00Z", ask="1085", head="ab" * 10 + b[:4], base="aa" * 10)
    _tracecount1228_job(con, "r1", "rb-swarm-held-1228", brief_id="rb-swarm-held-1228", ended="2026-12-27T11:00Z", ask="1085")
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                ("rb-swarm-held-1228", "/repo/swarm/.git", "lane/rb-swarm-held-1228-swarm", merge, "r1", "proof", "2026-12-27T12:00Z", "2026-12-27T12:01Z", None))
    con.commit()
    data = _tracecount1228_views.trace_data(con, 1085, root=root)
    for b in ("bf-slice-a-1228", "bf-slice-b-1228"):
        row = next(r for r in data["landing"] if r["brief_id"] == b)
        assert row["state"] == "landed", b


def test_ingest_fill_trace_does_not_hold_the_write_lock_while_reading_briefs(_tracecount1228_trace_db, monkeypatch):
    con, root = _tracecount1228_trace_db
    _tracecount1228_job(con, "o1", "bf-hold-1228", brief_id="bf-hold-1228", ended="2026-12-27T10:00Z")
    con.commit()
    (root / "done").mkdir()
    (root / "done" / "bf-hold-1228.md").write_text("cwd: /w/foo\nlane: any\nby: swarm\nASKS 1228 Do it.\n")
    reads = []
    original = _tracecount1228_T.brief_text_at
    def read_while_writing(path, job):
        other = _tracecount1228_sqlite3.connect(path / "telemetry.db", timeout=0.05)
        try:
            other.execute("INSERT INTO tune (ts, lane, old, new, reason) VALUES ('t',?,'a','b','r')", (f"l{len(reads)}",))
            other.commit()
        finally:
            other.close()
        reads.append(job)
        return original(path, job)
    monkeypatch.setattr(_tracecount1228_T, "brief_text_at", read_while_writing)
    _tracecount1228_ingest._fill_trace(con, now=_tracecount1228_dt.datetime(2026, 12, 28, 12, tzinfo=_tracecount1228_dt.timezone.utc), days=7)
    assert reads and len(con.execute("SELECT * FROM tune").fetchall()) == len(reads)
    assert con.execute("SELECT repo FROM jobs WHERE job='bf-hold-1228'").fetchone()[0] == "foo"

# merged from test_trace_count2_1228.py
"""trace hand-count fixes: build names vs brief_type, hand-queued review ask, one landing per merge, token-burning held attempts."""
import datetime as _tracecount21228_dt
import json as _tracecount21228_json

import pytest as _tracecount21228_pytest

from swarm.addons import views as _tracecount21228_views
from swarm.core import telemetry as _tracecount21228_T, telemetry_ingest as _tracecount21228_ingest
from swarm.core import telemetry_parse as _tracecount21228_P

from fixtures_trace import trace_db as _tracecount21228_trace_db


def _tracecount21228_job(con, rid, job, *, brief_id=None, ended, ask="1080", kind="work", brief_type="build", head=None, base=None):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,ended,ok,success,head_sha,base_sha,ask_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "commandcode", brief_id or job, kind, brief_type, ended, 1, 1, head, base, ask))


def test_a_build_named_bf_stays_a_build_even_when_brief_type_was_review(_tracecount21228_trace_db):
    con, root = _tracecount21228_trace_db
    merge = "d609f96531" + "0" * 30
    for job in ("bf-lane-autocap2-1228", "bf-box-first-place-1228b"):
        _tracecount21228_job(con, "j-" + job, job, ended="2026-12-28T07:00Z", brief_type="review")
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts) VALUES (?,?,?,?,?,?,?,?)",
                    (job, "/repo/swarm/.git", f"lane/{job}-swarm", merge if job.endswith("autocap2-1228") else "e" * 40, "j-" + job,
                     "proof", "2026-12-28T08:00Z", "2026-12-28T08:01Z"))
    con.commit()
    data = _tracecount21228_views.trace_data(con, 1080, root=root)
    assert set(data["briefs"]) == {"bf-lane-autocap2-1228", "bf-box-first-place-1228b"}
    assert {r["brief_id"] for r in data["landing"] if r["state"] == "landed"} == set(data["briefs"])
    assert {r["brief_type"] for r in data["jobs"]} == {"build"}
    assert _tracecount21228_T.brief_type("bf-lane-autocap2-1228", "Trade the cap for a safer default. The review noted a regression.") == "build"


def test_hand_queued_review_takes_its_own_campaign_header_and_backfills_nulls(_tracecount21228_trace_db):
    con, root = _tracecount21228_trace_db
    (root / "done").mkdir()
    text = "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nReview the merge.\n"
    (root / "done" / "rv-cap1080-merge-1228.md").write_text(text)
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok,ask_id) VALUES (?,?,?,?,?,?,1,NULL)",
                ("r1", "rv-cap1080-merge-1228", "commandcode", "rv", "review", "2026-12-28T07:00Z"))
    con.commit()
    now = _tracecount21228_dt.datetime(2026, 12, 28, 12, tzinfo=_tracecount21228_dt.timezone.utc)
    start = now - _tracecount21228_dt.timedelta(minutes=5)
    assert _tracecount21228_ingest.outcome("rv-cap1080-merge-1228", "commandcode", "ok", "VERDICT: land", now, start, set())["ask_id"] == "1080"
    _tracecount21228_ingest._fill_trace(con, now=now, days=7)
    assert con.execute("SELECT ask_id FROM jobs WHERE job='rv-cap1080-merge-1228'").fetchone() == ("1080",)


def test_a_brief_and_its_replay_sharing_one_merge_count_as_one_landing(_tracecount21228_trace_db):
    con, root = _tracecount21228_trace_db
    merge = "d609f96531" + "0" * 30
    for job in ("bf-capclamp-1228", "rb-swarm-bf-capclamp-1228"):
        _tracecount21228_job(con, "j-" + job, job, ended="2026-12-28T07:00Z")
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts) VALUES (?,?,?,?,?,?,?,?)",
                    (job, "/repo/swarm/.git", f"lane/{job}-swarm", merge, "j-" + job, "proof",
                     "2026-12-28T08:00Z", "2026-12-28T08:01Z"))
    con.commit()
    data = _tracecount21228_views.trace_data(con, 1080, root=root)
    landed = [r for r in data["landing"] if r["state"].startswith("landed")]
    assert len(landed) == 1 and landed[0]["brief_id"] == "bf-capclamp-1228" and landed[0]["merge_sha"] == merge
    assert data["totals"]["landed"] == 1


def test_a_held_attempt_that_used_its_own_tokens_has_a_jobs_row_and_quoted_lines_do_not_count(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(_tracecount21228_json.dumps({"lanes": lanes}))
    (root / "done" / "bf-lane-autocap2-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the cap.\n")
    (root / "done" / "bf-quoted-held-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    t0 = 1798438633   # 2026-12-28 06:17:13Z
    (root / "out" / "bf-lane-autocap2-1228.commandcode.log").write_text(
        f"sandbox ssh job15.bf-lane-autocap2-1228 rc=0\nbox-speed tps=66.57 t0={t0}\n"
        f"box-tokens in=184523 out=53112 cache=4373760 cr=4373760 cw=0 reason=37572 model=commandcode/deepseek/deepseek-v4.1-flash "
        f"variant=default gen_ms=772518 gen_tok=53112 t0={t0} tool_calls=62\n"
        f"box-tokens in=777 out=666 cache=0 t0={t0 + 30}\n"
        "box-tokens in=999 out=888 cache=0 t0=1700000000\n"
        f"box-resources mem_kb=1423764 cpu_s=208.74 t0={t0}\n")
    (root / "out" / "bf-quoted-held-1228.commandcode.log").write_text(
        "sandbox ssh job16.bf-quoted-held-1228 rc=0\n"
        "the report quoted:\nbox-tokens in=111 out=222 cache=0 t0=1798441230\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T06:17Z\tcommandcode\tbf-lane-autocap2-1228\tstart",
        "2026-12-28T06:30Z\tcommandcode\tbf-lane-autocap2-1228\theld\toffload blocked, needs host",
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-held-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-held-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(_tracecount21228_T, "ROOT", root)
    monkeypatch.setattr(_tracecount21228_T.routing, "PATH", root / "routing.json")
    now = _tracecount21228_dt.datetime(2026, 12, 28, 12, 0, tzinfo=_tracecount21228_dt.timezone.utc)
    assert _tracecount21228_T.ingest(now, lanes, db=root / "missing-opencode.db") == 1
    con = _tracecount21228_T.connect()
    try:
        row = con.execute("SELECT job,lane,tokens_in,tokens_out,ask_id,brief_type FROM jobs").fetchall()
        assert row == [("bf-lane-autocap2-1228", "commandcode", 184523, 53112, "1080", "build")], row
    finally:
        con.close()


def test_a_quoted_line_inside_the_window_is_not_charged_to_the_attempt(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(_tracecount21228_json.dumps({"lanes": lanes}))
    (root / "done" / "bf-quoted-in-window-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    own = 1798440000      # outside it: a rerun of another attempt
    (root / "out" / "bf-quoted-in-window-1228.commandcode.log").write_text(
        "sandbox ssh job17.bf-quoted-in-window-1228 rc=0\n"
        "the report quoted another job:\n"
        f"box-tokens in=111 out=222 cache=0 t0={inside}\n"
        f"box-speed tps=9.99 t0={inside}\nbox-tokens in=333 out=444 cache=0 t0={inside}\n"
        f"box-speed tps=1.23 t0={own}\nbox-tokens in=555 out=666 cache=7 cr=7 cw=0 reason=1 model=m/v variant=d "
        f"gen_ms=1 gen_tok=1 t0={own} tool_calls=1\n"
        f"box-resources mem_kb=1 cpu_s=1.00 t0={own}\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-in-window-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-in-window-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(_tracecount21228_T, "ROOT", root)
    monkeypatch.setattr(_tracecount21228_T.routing, "PATH", root / "routing.json")
    now = _tracecount21228_dt.datetime(2026, 12, 28, 12, 0, tzinfo=_tracecount21228_dt.timezone.utc)
    _tracecount21228_T.ingest(now, lanes, db=root / "missing-opencode.db")
    con = _tracecount21228_T.connect()
    try:
        rows = con.execute("SELECT job,tokens_in,tokens_out FROM jobs").fetchall()
        assert rows == [], rows
    finally:
        con.close()


def test_a_quoted_line_at_the_end_of_the_log_inside_the_window_is_not_charged(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(_tracecount21228_json.dumps({"lanes": lanes}))
    (root / "done" / "bf-quoted-eof-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    (root / "out" / "bf-quoted-eof-1228.commandcode.log").write_text(
        "sandbox ssh job18.bf-quoted-eof-1228 rc=0\n"
        "the report quoted:\n"
        f"box-tokens in=111 out=222 cache=0 t0={inside}\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-eof-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-eof-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(_tracecount21228_T, "ROOT", root)
    monkeypatch.setattr(_tracecount21228_T.routing, "PATH", root / "routing.json")
    now = _tracecount21228_dt.datetime(2026, 12, 28, 12, 0, tzinfo=_tracecount21228_dt.timezone.utc)
    _tracecount21228_T.ingest(now, lanes, db=root / "missing-opencode.db")
    con = _tracecount21228_T.connect()
    try:
        rows = con.execute("SELECT job,tokens_in,tokens_out FROM jobs").fetchall()
        assert rows == [], rows
    finally:
        con.close()


def test_a_quoted_pair_before_the_wrappers_speedless_closing_line_is_not_charged(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(_tracecount21228_json.dumps({"lanes": lanes}))
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    own = 1798441500     # 07:05Z, inside the window
    (root / "out" / "bf-quoted-pair-1228.commandcode.log").write_text(
        "sandbox ssh job19.bf-quoted-pair-1228 rc=0\njob output:\n"
        f"box-speed tps=9.99 t0={inside}\nbox-tokens in=111 out=222 cache=0 t0={inside}\n"
        f"box-tokens in=5 out=0 cache=0 cr=0 cw=0 reason=0 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own} tool_calls=1\n")
    monkeypatch.setattr(_tracecount21228_P, "ROOT", root)
    st = _tracecount21228_dt.datetime(2026, 12, 28, 7, 0, tzinfo=_tracecount21228_dt.timezone.utc)
    en = _tracecount21228_dt.datetime(2026, 12, 28, 7, 30, tzinfo=_tracecount21228_dt.timezone.utc)
    d = _tracecount21228_P.box_line("bf-quoted-pair-1228", "commandcode", st, en, log=False, root=root)
    assert d is not None and (d["in"], d["out"]) == (5, 0), d


def test_a_copy_of_another_jobs_line_after_the_trailer_does_not_lose_the_wrappers_own():
    own, other = 1798441500, 1700000000
    text = (f"sandbox ssh job20 rc=0\nbox-speed tps=1.00 t0={own}\n"
            f"box-tokens in=5 out=6 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own}\n"
            f"box-tokens in=999 out=888 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={other}\n"
            f"box-resources mem_kb=1 cpu_s=1.00 t0={own}\n")
    m = _tracecount21228_P._wrapper_trailer(text)
    assert m is not None and (m.group(1), m.group(2)) == ("5", "6")


@_tracecount21228_pytest.mark.parametrize("lag", [0, 1, 2, 120])
def test_the_wrappers_line_is_kept_when_the_sampler_started_a_little_earlier(lag):
    own = 1798441500
    text = (f"sandbox ssh job21 rc=0\nbox-speed tps=1.00 t0={own}\n"
            f"box-tokens in=5 out=6 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own}\n"
            f"box-resources mem_kb=1 cpu_s=1.00 t0={own - lag}\n")
    m = _tracecount21228_P._wrapper_trailer(text)
    assert m is not None and (m.group(1), m.group(2)) == ("5", "6")


def test_an_old_log_without_reason_fields_keeps_the_trailer_under_its_own_speed_line():
    from swarm.core.telemetry_parse import _wrapper_trailer
    text = ("sandbox agent37 x\nwork\nbox-speed tps=22.08 t0=1797918791\n"
            "box-tokens in=131643 out=4178 cache=0 t0=1797918791\nbox-resources mem_kb=1 cpu_s=1.0 t0=1797918791\n")
    assert _wrapper_trailer(text, 0).group(1) == "131643"

# merged from test_trace_msgs_1228.py
"""(msgs2): swarm trace ASK shows the ask's bus messages and sums cost per landing over every attempt and review."""
import contextlib
import io
import json as _tracemsgs1228_json
import sqlite3 as _tracemsgs1228_sqlite3
import types as _tracemsgs1228_types

import pytest as _tracemsgs1228_pytest

import swarm.cli as _tracemsgs1228_cli
from swarm.addons import views as _tracemsgs1228_views
from swarm.core import telemetry as _tracemsgs1228_T

from fixtures_trace import mkdb as _tracemsgs1228_mkdb


def _tracemsgs1228_job(con, rid, job, brief, ask, tokens_in=None, tokens_out=None, cost=None, kind="work", brief_type="build"):
    cols = ("id","job","lane","brief_id","kind","brief_type","repo","git_repo","queued","started","ended","ok","success","tokens_in","tokens_out","cost_usd","ask_id","landed")
    vals = (rid, job, "fw", brief, kind, brief_type, "wt", "swarm", "2026-12-28T09:00Z", "2026-12-28T09:01Z", "2026-12-28T09:02Z", 1, 1, tokens_in, tokens_out, cost, ask, 0)
    con.execute("INSERT INTO jobs (" + ",".join(cols) + ") VALUES (" + ",".join("?"*len(cols)) + ")", vals)


def _bus(tmp_path, monkeypatch, rows):
    db = tmp_path / "bus.sqlite"
    con = _tracemsgs1228_sqlite3.connect(db)
    con.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    con.executemany("INSERT INTO coordination_messages VALUES (?,?,?,?,?,?,?)", rows)
    con.commit(); con.close()
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(db))


def _trace(aid="1084", _tracemsgs1228_json=False):
    _tracemsgs1228_cli.cmd_trace(_tracemsgs1228_types.SimpleNamespace(id=aid, _tracemsgs1228_json=_tracemsgs1228_json))


def test_messages_line_shows_count_and_latest_three(tmp_path, monkeypatch, capsys):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    long_summary = "x" * 120
    _bus(tmp_path, monkeypatch, [
        (1, "orch", "job", "asks-1084", "ask", "first message", "2026-12-28T10:00:00Z"),
        (2, "job", "orch", "asks-1084", "reply", "second", "2026-12-28T10:01:00Z"),
        (3, "a", "b", "asks-1084", "note", long_summary, "2026-12-28T10:02:00Z"),
        (4, "c", "d", "asks-1084", "note", "fourth", "2026-12-28T10:03:00Z"),
        (5, "e", "f", "asks-900", "note", "other ask", "2026-12-28T10:04:00Z"),
        (6, "g", "h", "asks-1084", "note", "sixth", "2026-12-28T10:05:00Z"),
    ])
    _trace()
    out = capsys.readouterr().out
    line = [l for l in out.splitlines() if l.startswith("messages:")][0]
    assert line.startswith("messages: 5 bus messages: ")
    assert "10:05 g>h sixth" in line and "10:04 e>f fourth" not in line
    assert "10:03 c>d fourth" in line and "10:02 a>b " + long_summary[:80] in line
    assert line.endswith(long_summary[:80]) and "10:01 job>orch second" not in line
    assert "asks-900" not in line


def test_messages_all_rows_in_json(tmp_path, monkeypatch):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    _bus(tmp_path, monkeypatch, [
        (2, "job", "orch", "asks-1084", "reply", "second", "2026-12-28T10:01:00Z"),
        (1, "orch", "job", "asks-1084", "ask", "first", "2026-12-28T10:00:00Z"),
    ])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _tracemsgs1228_views.trace_view(_tracemsgs1228_T, "1084", root=root, as_json=True)
    data = _tracemsgs1228_json.loads(buf.getvalue())
    rows = data["messages"]
    assert [r["sequence"] for r in rows] == [1, 2]
    assert rows[0]["sender"] == "orch" and rows[0]["recipient"] == "job" and rows[0]["summary"] == "first"
    assert data["messages_missing"] is None


def test_missing_bus_db_says_so_instead_of_failing(tmp_path, monkeypatch, capsys):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    missing = tmp_path / "nope.sqlite"
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(missing))
    _trace()
    out = capsys.readouterr().out
    assert "no bus db" in out and str(missing) in out
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _tracemsgs1228_views.trace_view(_tracemsgs1228_T, "1084", root=root, as_json=True)
    data = _tracemsgs1228_json.loads(buf.getvalue())
    assert data["messages"] is None and "no bus db" in (data["messages_missing"] or "")


def test_bus_db_without_the_table_says_so(tmp_path, monkeypatch, capsys):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    db = tmp_path / "empty.sqlite"
    _tracemsgs1228_sqlite3.connect(db).close()
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(db))
    _trace()
    out = capsys.readouterr().out
    assert "no bus messages" in out


def test_cost_per_landing_sums_every_attempt_and_review(tmp_path, monkeypatch):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    merge = "feed" * 8
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084", tokens_in=800, tokens_out=200, cost=0.010)
    _tracemsgs1228_job(con, "r2", "bf-1084-demo-retry", "bf-1084-demo", "1084", tokens_in=100, tokens_out=50, cost=0.002)
    _tracemsgs1228_job(con, "v1", "rv-bf-1084-demo", "rv-bf-1084-demo", "1084", tokens_in=40, tokens_out=10, cost=0.002, kind="rv", brief_type="review")
    _tracemsgs1228_job(con, "r3", "rb-swarm-bf-1084-demo", "rb-swarm-bf-1084-demo", "1084", tokens_in=10, tokens_out=5, cost=0.001)
    _tracemsgs1228_job(con, "v2", "rv-rb-swarm-bf-1084-demo", "rv-rb-swarm-bf-1084-demo", "1084", tokens_in=1, tokens_out=1, cost=0.0005, kind="rv", brief_type="review")
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES (?,?,?,?,?,?,?,?,?)""", ("bf-1084-demo", "/repo/swarm/.git", "lane/bf-1084-demo-swarm", merge, "r1", "proof", "2026-12-28T10:30Z", "2026-12-28T10:31Z", None))
    con.commit()
    data = _tracemsgs1228_views.trace_data(con, 1084, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-1084-demo")
    assert row["cost_usd"] == _tracemsgs1228_pytest.approx(0.0155) and row["tokens"] == 1217
    assert row["unknown"] == 0
    lines = _tracemsgs1228_views.render_trace(data).splitlines()
    land = [l for l in lines if l.startswith("landing:")][0]
    assert "cost=$0.0155 tokens=1217" in land and "(0 unknown)" not in land


def test_cost_per_landing_shows_unknown_when_rows_lack_data(tmp_path, monkeypatch):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    merge = "feed" * 8
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    _tracemsgs1228_job(con, "r2", "bf-1084-demo-retry", "bf-1084-demo", "1084", tokens_in=100, tokens_out=50, cost=0.002)
    _tracemsgs1228_job(con, "v1", "rv-bf-1084-demo", "rv-bf-1084-demo", "1084", tokens_in=40, tokens_out=10)
    con.execute("""INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome)
        VALUES (?,?,?,?,?,?,?,?,?)""", ("bf-1084-demo", "/repo/swarm/.git", "lane/bf-1084-demo-swarm", merge, "r1", "proof", "2026-12-28T10:30Z", "2026-12-28T10:31Z", None))
    con.commit()
    data = _tracemsgs1228_views.trace_data(con, 1084, root=root)
    row = next(r for r in data["landing"] if r["brief_id"] == "bf-1084-demo")
    assert row["cost_usd"] == _tracemsgs1228_pytest.approx(0.002) and row["tokens"] == 200
    assert row["unknown"] == 1
    lines = _tracemsgs1228_views.render_trace(data).splitlines()
    land = [l for l in lines if l.startswith("landing:")][0]
    assert "cost=$0.002 tokens=200 (1 unknown)" in land


def test_bus_db_path_is_read_from_site_bus_config(tmp_path, monkeypatch):
    con, root = _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    _tracemsgs1228_job(con, "r1", "bf-1084-demo", "bf-1084-demo", "1084")
    con.commit()
    bus = tmp_path / "install" / "bin" / "bus_tool.py"
    bus.parent.mkdir(parents=True)
    db = tmp_path / "install" / "state" / "state.sqlite"
    db.parent.mkdir(parents=True)
    b = _tracemsgs1228_sqlite3.connect(db)
    b.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    b.execute("INSERT INTO coordination_messages VALUES (1,'orch','job','asks-1084','ask','from config','2026-12-28T10:00:00Z')")
    b.commit(); b.close()
    routing = tmp_path / "routing.json"
    routing.write_text(_tracemsgs1228_json.dumps({"lanes": {}, "site": {"bus": str(bus)}}))
    monkeypatch.setattr(_tracemsgs1228_T.routing, "PATH", routing)
    monkeypatch.delenv("AGENT_HOST_STATE_DB", raising=False)
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert reason is None and [r["summary"] for r in rows] == ["from config"]
    assert latest[0]["summary"] == "from config"


def test_no_bus_configured_is_reported_not_guessed(tmp_path, monkeypatch):
    _tracemsgs1228_mkdb(tmp_path, monkeypatch)
    routing = tmp_path / "routing.json"
    routing.write_text(_tracemsgs1228_json.dumps({"lanes": {}}))
    monkeypatch.setattr(_tracemsgs1228_T.routing, "PATH", routing)
    monkeypatch.delenv("AGENT_HOST_STATE_DB", raising=False)
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert rows is None and latest is None and "no bus configured" in reason

def _board_bus_db(path, rows):
    con = _tracemsgs1228_sqlite3.connect(path)
    con.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, message_id TEXT, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT, class TEXT NOT NULL DEFAULT 'mail')")
    con.executemany("INSERT INTO coordination_messages (sequence,message_id,sender,recipient,task_id,kind,summary,created_at,class) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit(); con.close()


def _clean_bus_env(monkeypatch, tmp_path):
    for k in ("AGENT_HOST_STATE_DB", "AGENT_HOST_BUS_BACKEND", "AGENT_HOST_BOARD_DB",
              "AGENT_HOST_BOARD_DATA_DIR", "AGENT_HOST_BUS_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_HOST_BUS_CONFIG", str(tmp_path / "no-bus.json"))


def test_bus_board_env_reads_board_db_and_skips_copy_rows(tmp_path, monkeypatch):
    _clean_bus_env(monkeypatch, tmp_path)
    db = tmp_path / "board.db"
    _board_bus_db(db, [
        (1, "m1", "orch", "job", "asks-1084", "ask", "mail row", "2026-12-28T10:00:00Z", "mail"),
        (2, "m2", "hook", "job", "asks-1084", "note", "copy row", "2026-12-28T10:01:00Z", "copy"),
    ])
    monkeypatch.setenv("AGENT_HOST_BUS_BACKEND", "board")
    monkeypatch.setenv("AGENT_HOST_BOARD_DB", str(db))
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert reason is None
    assert [r["summary"] for r in rows] == ["mail row"]
    assert [r["summary"] for r in latest] == ["mail row"]


def test_bus_board_config_file_reads_data_dir_board_db(tmp_path, monkeypatch):
    _clean_bus_env(monkeypatch, tmp_path)
    data = tmp_path / "board-data"
    data.mkdir()
    _board_bus_db(data / "board.db", [
        (1, "m1", "orch", "job", "asks-1084", "ask", "from board config", "2026-12-28T10:00:00Z", "mail"),
    ])
    cfg = tmp_path / "bus.json"
    cfg.write_text(_tracemsgs1228_json.dumps({"backend": "board", "board_data_dir": str(data)}))
    monkeypatch.setenv("AGENT_HOST_BUS_CONFIG", str(cfg))
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert reason is None
    assert [r["summary"] for r in rows] == ["from board config"]


def test_bus_old_backend_keeps_legacy_site_bus_db(tmp_path, monkeypatch):
    _clean_bus_env(monkeypatch, tmp_path)
    bus = tmp_path / "install" / "bin" / "bus_tool.py"
    bus.parent.mkdir(parents=True)
    db = tmp_path / "install" / "state" / "state.sqlite"
    db.parent.mkdir(parents=True)
    b = _tracemsgs1228_sqlite3.connect(db)
    b.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    b.execute("INSERT INTO coordination_messages VALUES (1,'orch','job','asks-1084','ask','legacy row','2026-12-28T10:00:00Z')")
    b.commit(); b.close()
    board_db = tmp_path / "board.db"
    _board_bus_db(board_db, [(1, "m1", "orch", "job", "asks-1084", "ask", "wrong db", "2026-12-28T10:00:00Z", "mail")])
    monkeypatch.setenv("AGENT_HOST_BOARD_DB", str(board_db))
    routing = tmp_path / "routing.json"
    routing.write_text(_tracemsgs1228_json.dumps({"lanes": {}, "site": {"bus": str(bus)}}))
    monkeypatch.setattr(_tracemsgs1228_T.routing, "PATH", routing)
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert reason is None and [r["summary"] for r in rows] == ["legacy row"]


def test_bus_state_db_env_override_wins_in_board_mode(tmp_path, monkeypatch):
    _clean_bus_env(monkeypatch, tmp_path)
    board_db = tmp_path / "board.db"
    _board_bus_db(board_db, [(1, "m1", "orch", "job", "asks-1084", "ask", "board row", "2026-12-28T10:00:00Z", "mail")])
    explicit = tmp_path / "explicit.sqlite"
    b = _tracemsgs1228_sqlite3.connect(explicit)
    b.execute("CREATE TABLE coordination_messages (sequence INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, task_id TEXT, kind TEXT, summary TEXT, created_at TEXT)")
    b.execute("INSERT INTO coordination_messages VALUES (1,'orch','job','asks-1084','ask','explicit row','2026-12-28T10:00:00Z')")
    b.commit(); b.close()
    monkeypatch.setenv("AGENT_HOST_BUS_BACKEND", "board")
    monkeypatch.setenv("AGENT_HOST_BOARD_DB", str(board_db))
    monkeypatch.setenv("AGENT_HOST_STATE_DB", str(explicit))
    rows, latest, reason = _tracemsgs1228_views.bus_messages("1084")
    assert reason is None and [r["summary"] for r in rows] == ["explicit row"]


# merged from test_trace_stages_1228.py
"""ASKS stage slices: stage stamps per job and per ask are hand-countable in swarm trace."""
import datetime as _tracestages1228_dt
import json as _tracestages1228_json

from swarm.addons import views as _tracestages1228_views
from swarm.core import telemetry as _tracestages1228_T
from swarm.core import telemetry_ingest as _tracestages1228_ingest

from fixtures_trace import mkdb as _tracestages1228_mkdb


def test_stage_stamps_render_a_hand_counted_stages_line(tmp_path, monkeypatch, capsys):
    con, root = _tracestages1228_mkdb(tmp_path, monkeypatch)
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
        _tracestages1228_views.trace_view(_tracestages1228_T, "1228", root=root)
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
    con, root = _tracestages1228_mkdb(tmp_path, monkeypatch)
    try:
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok) VALUES ('b1','bf-1228-b','fw','2026-12-20T10:00Z',1)")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r1','rv-bf-1228-b','fw','2026-12-20T10:10Z',1,'1228')")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r2','rv2-bf-1228-b','fw','2026-12-20T10:20Z',1,'1228')")
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok,ask_id) VALUES ('r3','rv-other-1228','fw','2026-12-20T10:30Z',1,'999')")
        con.commit()
        cut = _tracestages1228_dt.datetime(2026, 12, 19, tzinfo=_tracestages1228_dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        assert _tracestages1228_ingest.fill_review_links(con, cut) >= 1
        got = con.execute("SELECT review_job_id FROM jobs WHERE job='bf-1228-b'").fetchone()[0]
        assert got == "rv-bf-1228-b,rv2-bf-1228-b", got
        assert con.execute("SELECT review_job_id FROM jobs WHERE job='rv-other-1228'").fetchone()[0] is None
    finally:
        con.close()


def test_backfill_stamps_reads_the_settings_record(tmp_path, monkeypatch):
    con, root = _tracestages1228_mkdb(tmp_path, monkeypatch)
    try:
        (root / "out").mkdir()
        (root / "out" / "bf-1228-c.fw.json").write_text(_tracestages1228_json.dumps(
            {"job": "bf-1228-c", "started": 100.0, "first_edit_ts": "2026-12-20T10:02:30Z",
             "tests_started": "2026-12-20T10:03:10Z", "tests_ended": "2026-12-20T10:04:50Z"}))
        con.execute("INSERT INTO jobs (id,job,lane,ended,ok) VALUES ('c1','bf-1228-c','fw','2026-12-20T10:20Z',1)")
        con.commit()
        cut = _tracestages1228_dt.datetime(2026, 12, 19, tzinfo=_tracestages1228_dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        assert _tracestages1228_ingest.backfill_stamps(con, cut) >= 1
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
    con, _ = _tracestages1228_mkdb(tmp_path, monkeypatch)
    try:
        con.execute("INSERT INTO lands (brief_id,repo,merge_sha,outcome,live_ts) VALUES (?,?,?,?,NULL)",
                    ("bf-1228-d", str(repo / ".git"), sha, None))
        con.commit()
        monkeypatch.chdir(tmp_path)   # ingest can run from any cwd
        assert _tracestages1228_ingest.fill_live(con, repo) == 1
        assert con.execute("SELECT live_ts FROM lands WHERE brief_id='bf-1228-d'").fetchone() == ("2026-12-20T10:40Z",)
    finally:
        con.close()

# merged from test_trace_waste_1228.py
"""waste slice (d): one daily line of tokens/hours that led to nothing, split by cause; hand-counted fixture."""
import datetime as _tracewaste1228_dt
import types as _tracewaste1228_types

from swarm.addons import operator
from swarm.core import telemetry as _tracewaste1228_T
from swarm.core import telemetry_ingest as _tracewaste1228_ingest

from fixtures_trace import mkdb as _tracewaste1228_mkdb


def _tracewaste1228_job(con, rid, job, ti, dur, ok=1, success=1, fc=None, landed=0, brief_type="build"):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,brief_type,queued,started,ended,dur_s,ok,success,fail_cause,
        tokens_in,tokens_out,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "fw", job, brief_type, "2026-12-20T09:00Z", "2026-12-20T09:00Z", "2026-12-20T10:00Z",
         dur, ok, success, fc, ti, 0, landed))


def test_waste_day_matches_a_hand_count_and_lands_in_the_digest_line(tmp_path, monkeypatch):
    con, root = _tracewaste1228_mkdb(tmp_path, monkeypatch)
    # landed work is never waste; failed/rejected/duplicate/person/unknown are one bucket each
    _tracewaste1228_job(con, "j1", "bf-1-land", 100, 3600, landed=1)
    _tracewaste1228_job(con, "j2", "bf-2-fail", 200, 1800, ok=0, success=0)
    _tracewaste1228_job(con, "j3", "bf-3-dup", 300, 900)
    _tracewaste1228_job(con, "j4", "bf-4-drop", 400, 600)
    _tracewaste1228_job(con, "j5", "bf-5-person", 500, 1200, ok=0, success=0, fc="input_required")
    _tracewaste1228_job(con, "j6", "bf-6-unknown", 600, 1800)
    con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts,outcome) "
                "VALUES ('bf-3-dup','r','lane/bf-3-dup-swarm','a'*40,'j3','proof','2026-12-20T10:30Z','2026-12-20T10:30Z','duplicate')")
    con.commit()
    (root / "dropped.tsv").write_text("lane/bf-4-drop-swarm\trejected: no value\t\n"
                                      "lane/bf-1-land-swarm\tlanded:" + "b" * 40 + "\t\n")
    assert _tracewaste1228_ingest.fill_drop_reasons(con, root) == 1
    con.commit()
    assert con.execute("SELECT drop_reason FROM jobs WHERE job='bf-4-drop'").fetchone() == ("rejected: no value",)
    assert con.execute("SELECT drop_reason FROM jobs WHERE job='bf-1-land'").fetchone() == (None,)

    now = _tracewaste1228_dt.datetime(2026, 12, 20, 12, 0, tzinfo=_tracewaste1228_dt.timezone.utc)
    got = _tracewaste1228_T.waste_day(con, now=now, days=1)
    assert got == {"2026-12-20": {
        "duplicate": dict(jobs=1, tokens=300, hours=0.25),
        "dropped": dict(jobs=1, tokens=400, hours=0.17),
        "failed": dict(jobs=1, tokens=200, hours=0.5),
        "person": dict(jobs=1, tokens=500, hours=0.33),
        "unknown": dict(jobs=1, tokens=600, hours=0.5),
    }}, got

    env = _tracewaste1228_types.SimpleNamespace(ROOT=root, telemetry_file=lambda r: r / "telemetry.db", tele=lambda: _tracewaste1228_T)
    line = operator.waste_line(now, env=env)
    assert line == ("waste 2026-12-20: 2000 tokens / 1.75 h led to nothing "
                    "(duplicate 300/0.25h, dropped 400/0.17h, failed 200/0.50h, person 500/0.33h; unknown 600/0.50h)"), line
    con.close()


def test_ok_review_and_scan_are_not_waste_but_their_failures_are(tmp_path, monkeypatch):
    con, root = _tracewaste1228_mkdb(tmp_path, monkeypatch)
    _tracewaste1228_job(con, "r1", "bf-r1", 100, 3600, brief_type="review")
    _tracewaste1228_job(con, "s1", "bf-s1", 100, 3600, brief_type="scan")
    _tracewaste1228_job(con, "r2", "bf-r2", 200, 1800, ok=0, success=0, brief_type="review")
    _tracewaste1228_job(con, "b1", "bf-b1-drop", 400, 600)
    _tracewaste1228_job(con, "b2", "bf-b2-unknown", 600, 1800)
    con.commit()
    (root / "dropped.tsv").write_text("lane/bf-b1-drop-swarm\trejected: no value\t\n")
    assert _tracewaste1228_ingest.fill_drop_reasons(con, root) == 1
    con.commit()

    now = _tracewaste1228_dt.datetime(2026, 12, 20, 12, 0, tzinfo=_tracewaste1228_dt.timezone.utc)
    got = _tracewaste1228_T.waste_day(con, now=now, days=1)
    assert got == {"2026-12-20": {
        "dropped": dict(jobs=1, tokens=400, hours=0.17),
        "failed": dict(jobs=1, tokens=200, hours=0.5),
        "unknown": dict(jobs=1, tokens=600, hours=0.5),
    }}, got
    con.close()
