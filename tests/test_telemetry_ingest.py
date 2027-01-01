"""Golden test for the job-ingest block moved to swarm.core.telemetry_ingest.

Ingests a small fixture (STATUS rows, one box log, one opencode session, pool usage/tune, one settings record)
and compares every table's rows with values recorded once from git main's telemetry.py before the move.
The expected values are data here: this test never calls git and never opens the live telemetry.db.
"""
import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys
import threading
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry as T
from swarm.core import telemetry_ingest

NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
LANES = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 3, "plan_usd": 30, "plan_period": "month"},
         "vc": {"model": "vercel/y", "gateway": "vercel", "cap": 2}}
EXPECTED = json.loads(r'''{"account_flag":[["2026-12-20T12:00Z","vc","pass_remaining","0.9000"],["2026-12-20T12:00Z","vc","vercel_balance","12.50"]],"attempt":[],"claude_usage":[],"claude_usage_proj":[],"claude_usage_proj_sess":[],"command_usage":[],"failures":[["b2","fw","fireworks/x","2026-12-20T11:15Z","noop","no change","b2","unknown","w","31","build","work","1","1","None","lane","cwd: /w\nlane: fw\nfix the thing\n","report_only","no change\n"],["f1","fw","fireworks/x","2026-12-20T11:35Z","server_5xx","timestamp=t level=ERROR message=\"stream error\"","f1","unknown","w","31","build","work","1","1","None","provider","cwd: /w\nlane: fw\nfix the thing\n","None",""]],"failures_dedup":[["1"]],"host_meter":[],"job_settings":[["b1|fw|2026-12-20T11:05Z","b1","fw","2026-12-20T11:00Z","fireworks/x","0","high","","3","1","1.0","0.1","host","","","0","0","0","None"]],"job_submitters":[["b1|fw|2026-12-20T11:05Z","unknown","b1"],["b2|fw|2026-12-20T11:15Z","unknown","b2"],["rv-b1|fw|2026-12-20T11:25Z","unknown","rv-b1"],["f1|fw|2026-12-20T11:35Z","unknown","f1"],["box1|fw|2026-12-20T11:50Z","unknown","box1"]],"jobs":[["b1|fw|2026-12-20T11:05Z","b1","fw","fireworks","fireworks/x","work","w","build","2026-12-20T10:55Z","2026-12-20T11:00Z","2026-12-20T11:05Z","300.0","300.0","1","None","1","300","50","None","0.02","0","reported","0.02","b1","1","fireworks","fireworks","None","unknown","30.0","fireworks/x","None","x","high","0","0","host","300","None","None","50","0","None","None","None","None","None","None","sess1","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","rv-b1","None","None"],["b2|fw|2026-12-20T11:15Z","b2","fw","fireworks","fireworks/x","work","w","build","2026-12-20T10:55Z","2026-12-20T11:10Z","2026-12-20T11:15Z","300.0","900.0","0","noop","0","None","None","None","0.0","0","plan","None","b2","1","fireworks","fireworks","None","unknown","30.0","fireworks/x","None","x","provider default","0","0","None","None","None","None","None","None","None","None","None","None","None","None","None","{\"brief_id\": \"config\", \"provider_key\": \"config\", \"route\": \"config\", \"plan_usd\": \"config\", \"plan_name\": \"config\", \"model_req\": \"config\", \"model_key\": \"config\", \"effort\": \"config\", \"fast\": \"config\", \"boost\": \"config\"}","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None"],["rv-b1|fw|2026-12-20T11:25Z","rv-b1","fw","fireworks","fireworks/x","rv","w","review","2026-12-20T10:55Z","2026-12-20T11:20Z","2026-12-20T11:25Z","300.0","1500.0","1","None","1","None","None","None","0.0","0","plan","None","rv-b1","1","fireworks","fireworks","None","unknown","30.0","fireworks/x","None","x","provider default","0","0","None","None","None","None","None","None","None","None","None","None","None","None","None","{\"brief_id\": \"config\", \"provider_key\": \"config\", \"route\": \"config\", \"plan_usd\": \"config\", \"plan_name\": \"config\", \"model_req\": \"config\", \"model_key\": \"config\", \"effort\": \"config\", \"fast\": \"config\", \"boost\": \"config\"}","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None"],["f1|fw|2026-12-20T11:35Z","f1","fw","fireworks","fireworks/x","work","w","build","2026-12-20T10:55Z","2026-12-20T11:30Z","2026-12-20T11:35Z","300.0","2100.0","0","timeout","0","None","None","None","0.0","0","plan","None","f1","1","fireworks","fireworks","None","unknown","30.0","fireworks/x","None","x","provider default","0","0","None","None","None","None","None","None","None","None","None","None","None","None","None","{\"brief_id\": \"config\", \"provider_key\": \"config\", \"route\": \"config\", \"plan_usd\": \"config\", \"plan_name\": \"config\", \"model_req\": \"config\", \"model_key\": \"config\", \"effort\": \"config\", \"fast\": \"config\", \"boost\": \"config\"}","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None","None"],["box1|fw|2026-12-20T11:50Z","box1","fw","fireworks","fireworks/x","work","w","build","2026-12-20T10:55Z","2026-12-20T11:40Z","2026-12-20T11:50Z","600.0","2700.0","1","None","1","None","None","None","0.0","0","plan","None","box1","1","fireworks","fireworks","None","unknown","30.0","fireworks/x","None","x","provider default","0","0","None","None","None","None","None","None","None","None","None","None","None","None","None","{\"brief_id\": \"config\", \"provider_key\": \"config\", \"route\": \"config\", \"plan_usd\": \"config\", \"plan_name\": \"config\", \"model_req\": \"config\", \"model_key\": \"config\", \"effort\": \"config\", \"fast\": \"config\", \"boost\": \"config\"}","None","None","None","None","None","None","None","agent37","bx9","None","None","None","None","None","None","None","None","None","None","None","None","None","None"]],"lands":[],"lane_hist":[["fw","2026-12-20T12:00Z","fireworks","fireworks","None","fireworks/x","30.0","month","None","1","routing.json"],["vc","2026-12-20T12:00Z","vercel","vercel","None","vercel/y","None","None","None","1","routing.json"]],"lane_obs":[],"message":[],"meter":[["2026-12-20T12:00Z","vc","window5h","0.25","0.75","None"],["2026-12-20T12:00Z","vc","pass","0.1","0.9","None"]],"plan":[],"speed":[],"sqlite_sequence":[],"step":[],"swarm_day":[],"task":[],"tune":[["2026-12-20T11:00Z","fw","1","2","test tune"]]}''')


def build(root):
    root = pathlib.Path(root)
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    (root / "done" / "b1.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "done" / "b2.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "done" / "rv-b1.md").write_text("cwd: /w\nlane: fw\nreview b1\n")
    (root / "done" / "f1.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "done" / "box1.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    qts = dt.datetime(2026, 12, 20, 10, 55, tzinfo=dt.timezone.utc).timestamp()
    for n in ("b1", "b2", "rv-b1", "f1", "box1"):
        os.utime(root / "done" / f"{n}.md", (qts, qts))
    rows = [
        "2026-12-20T11:00Z\tfw\tb1\tstart",
        "2026-12-20T11:05Z\tfw\tb1\tok\tcommits=1 sha=abc\t300s\tb1.fw.log",
        "2026-12-20T11:10Z\tfw\tb2\tstart",
        "2026-12-20T11:15Z\tfw\tb2\tok\tno-change\t300s\tb2.fw.log",
        "2026-12-20T11:20Z\tfw\trv-b1\tstart",
        "2026-12-20T11:25Z\tfw\trv-b1\tok\tverdict=land landed=1\t300s\trv-b1.fw.log",
        "2026-12-20T11:30Z\tfw\tf1\tstart",
        "2026-12-20T11:35Z\tfw\tf1\tfail rc=124\tno-change\t300s\tf1.fw.log",
        "2026-12-20T11:40Z\tfw\tbox1\tstart",
        "2026-12-20T11:45Z\tfw\tbox1\tsandbox\tagent37\tbx9\trc=0",
        "2026-12-20T11:50Z\tfw\tbox1\tok\tcommits=1 sha=def\t600s\tbox1.fw.log",
    ]
    (root / "STATUS.tsv").write_text("\n".join(rows) + "\n")
    (root / "POOL_USAGE.tsv").write_text("1797768000\tvercel\t3\twindow5h=0.2500 pass=0.1000 balance=12.50\n")
    (root / "POOL_TUNE.tsv").write_text("ts\tlane\told\tnew\treason\n2026-12-20T11:00Z\tfw\t1\t2\ttest tune\n")
    (root / "out" / "box1.fw.log").write_text(
        "sandbox agent37 box\n"
        "box-speed tps=50.0 t0=1700000000\n"
        "box-tokens in=100 out=20 cache=5 cr=4 cw=1 reason=3 model=fireworks/x variant=high gen_ms=400 gen_tok=20 t0=1700000000\n"
        "box-resources mem_kb=2048 cpu_s=12.5 t0=1700000000\n")
    (root / "out" / "f1.fw.log").write_text('timestamp=t level=ERROR message="stream error"\n')
    (root / "out" / "rv-b1.fw.log").write_text("review done\nVERDICT: land\n")
    (root / "out" / "b1.fw.log").write_text("ok\n")
    (root / "out" / "b2.fw.log").write_text("no change\n")
    st = dt.datetime(2026, 12, 20, 11, 0, tzinfo=dt.timezone.utc)
    (root / "out" / "b1.fw.json").write_text(json.dumps({"started": st.timestamp(), "model_eff": "fireworks/x", "boost": 0, "variant": "high", "speed": "", "cap": 3, "running": 1, "price_mult": 1.0, "load": 0.1, "where_run": "host", "model_pin": "", "frame": "", "surge": 0}))
    oc = sqlite3.connect(root / "oc.db")
    oc.execute("CREATE TABLE session (id TEXT, directory TEXT, time_created INTEGER, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, cost REAL)")
    oc.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
    oc.execute("INSERT INTO session VALUES ('sess1', ?, ?, 300, 50, 0, 0.02)", (str(root / "work" / "b1"), int(st.timestamp() * 1000) + 60000))
    oc.commit()
    oc.close()
    return root


def dump(db):
    con = sqlite3.connect(db)
    try:
        out = {}
        for t, in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
            out[t] = [[str(v) for v in r] for r in con.execute(f"SELECT * FROM {t}").fetchall()]
    finally:
        con.close()
    return out


def test_plan_jobs_get_the_configured_list_price(tmp_path, configure):
    configure({"prices.models": {"accounts/fireworks/models/deepseek-v4p1-flash": {"in": 0.30, "cache": 0.006, "out": 1.20}}})
    model = "fireworks/accounts/fireworks/models/deepseek-v4p1-flash"
    lanes = {"fireworks": {"billing": "plan", "model": model}}
    con = T.connect(path=tmp_path / "telemetry.db")
    try:
        con.executemany("""INSERT INTO jobs (id, lane, model, cost_source, cost_usd, list_usd,
            tok_in_fresh, tok_cache_read, tok_output, tok_reasoning)
            VALUES (?, 'fireworks', ?, 'plan', 0, ?, 100000, 900000, 8000, 2000)""",
            [("a", model, None), ("b", model, 0.07), ("c", "unknown", None)])
        assert T.backfill_costs(con, lanes) == 1
        assert T.backfill_costs(con, lanes) == 0
        assert con.execute("""SELECT cost_usd, cost_source, list_usd, json_extract(prov, '$.list_usd')
            FROM jobs ORDER BY id""").fetchall() == [
            (0, "plan", 0.0474, "computed"), (0, "plan", 0.07, None), (0, "plan", None, None)]
    finally:
        con.close()


def test_router_model_gets_list_price_by_longest_substring(tmp_path, configure):
    configure({"prices.models": {"deepseek-v4p1-flash": {"in": 0.30, "cache": 0.006, "out": 1.20}}})
    model = "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"
    lanes = {"fireworks": {"billing": "plan", "model": model}}
    con = T.connect(path=tmp_path / "telemetry.db")
    try:
        con.execute("""INSERT INTO jobs (id, lane, model, cost_source, cost_usd, list_usd,
            tok_in_fresh, tok_cache_read, tok_output, tok_reasoning)
            VALUES ('a', 'fireworks', ?, 'plan', 0, NULL, 100000, 900000, 8000, 2000)""", (model,))
        assert T.backfill_costs(con, lanes) == 1
        assert con.execute("SELECT cost_source, list_usd FROM jobs WHERE id='a'").fetchone() == ("plan", 0.0474)
    finally:
        con.close()


def test_ingest_tables_match_main_golden(tmp_path, monkeypatch):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    assert T.ingest_failures(NOW, LANES) == 2
    T.backfill(root=root, db=root / "telemetry.db", ocdb=root / "oc.db", lanes=LANES, now=NOW)
    assert dump(root / "telemetry.db") == EXPECTED


def test_stamp_names_the_ledger_ingest_read_not_its_end(tmp_path, monkeypatch):
    """A STATUS row appended during ingest must stay newer than the stamp, or ready() never reads it."""
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    status, old = root / "STATUS.tsv", time.time() - 10
    os.utime(status, (old, old))
    T.ingest(NOW, LANES, db=root / "oc.db")
    os.utime(status, (old + 5, old + 5))   # a row lands after ingest read the ledger, before it wrote the stamp
    assert status.stat().st_mtime > (root / telemetry_ingest.STAMP).stat().st_mtime


def test_ingest_does_not_scan_messages_that_no_new_row_claims(tmp_path, monkeypatch):
    from swarm.core import telemetry_parse as P

    root = build(tmp_path)
    calls = []
    real = P.messages
    def spy(db, since, sessions=None, net=True):
        calls.append((sessions, net))
        return real(db, since, sessions=sessions, net=net)
    monkeypatch.setattr(P, "messages", spy)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest(NOW, LANES, db=root / "oc.db")
    assert not any(sessions is None for sessions, _net in calls), calls
    assert any(sessions == ["sess1"] and net is False for sessions, net in calls), calls


def test_job_run_in_its_own_folder_gets_its_tokens(tmp_path, monkeypatch):
    root = build(tmp_path); own = str(tmp_path / "state" / "nightly")
    st = dt.datetime(2026, 12, 20, 11, 0, tzinfo=dt.timezone.utc)
    rec = json.loads((root / "out" / "b1.fw.json").read_text())
    (root / "out" / "b1.fw.json").write_text(json.dumps({**rec, "cwd": own, "ended": st.timestamp() + 30}))
    oc = sqlite3.connect(root / "oc.db"); oc.execute("DELETE FROM session")
    for sid, d, off in (("mine", own, 2), ("earlier", own, -60), ("next", own, 40), ("other", str(tmp_path / "x" / "nightly"), 2)):
        oc.execute("INSERT INTO session VALUES (?, ?, ?, 300, 50, 0, 0.02)", (sid, d, int((st.timestamp() + off) * 1000)))
    oc.commit(); oc.close()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest(NOW, LANES, db=root / "oc.db")
    con = sqlite3.connect(root / "telemetry.db")
    try: assert con.execute("SELECT session_ids, tok_in_fresh FROM jobs WHERE job='b1'").fetchone() == ("mine", 300)
    finally: con.close()


def test_claude_tokens_are_read_from_the_home_transcripts_not_the_swarm_checkout(tmp_path, monkeypatch):
    """A swarm root that is a plain git checkout (no .claude folder) is not where Claude keeps its transcripts."""
    from swarm.core import telemetry_parse as P

    (tmp_path / "swarm").mkdir(); root = build(tmp_path / "swarm"); (root / ".git").mkdir()
    store = tmp_path / "home" / ".claude" / "projects" / "-w-b1"; store.mkdir(parents=True)
    usage = {"input_tokens": 1111, "output_tokens": 222}
    (store / "s1.jsonl").write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-20T11:01:00Z", "sessionId": "s1", "cwd": "/w/b1",
                                                "message": {"id": "m1", "role": "assistant", "model": "claude-sonnet-4-6", "usage": usage}}) + "\n")
    monkeypatch.setattr(P, "CLAUDE_PROJECTS", store.parent)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    monkeypatch.setattr(P, "CLAUDE_MAX_AGE_D", 10_000)
    lanes = {"fw": {**LANES["fw"], "tool": "claude"}}
    T.ingest(NOW, lanes, db=root / "none.db")
    con = sqlite3.connect(root / "telemetry.db")
    try: assert con.execute("SELECT tokens_in, tokens_out FROM jobs WHERE job='b1'").fetchone() == (1111, 222)
    finally: con.close()


@pytest.mark.parametrize("dry", [False, True])
def test_backfill_before_anything_was_recorded(tmp_path, monkeypatch, dry):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    for made in (False, True):   # first no database file, then an empty one without the jobs table
        if made: sqlite3.connect(root / "telemetry.db").close()
        rep = T.backfill(dry=dry, root=root, db=root / "telemetry.db", ocdb=root / "oc.db", lanes=LANES, now=NOW)
        assert rep["dry_run"] is dry and rep["rows"][0] == 0
        if dry: assert (root / "telemetry.db").exists() is made
        if not made: (root / "telemetry.db").unlink(missing_ok=True)


def test_box_resources_survive_without_box_tokens(tmp_path, monkeypatch):
    root = build(tmp_path)
    t0 = int((NOW - dt.timedelta(minutes=20)).timestamp())
    (root / "out" / "box1.fw.log").write_text(
        f"sandbox agent37 box rc=0\nbox-resources mem_kb=2048 cpu_s=12.5 t0={t0}\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT box_mem_peak_kb, box_cpu_s FROM jobs WHERE job='box1'").fetchone() == (2048, 12.5)
    finally:
        con.close()


def test_a_cancelled_job_is_not_listed_as_a_failure(tmp_path, monkeypatch):
    root = build(tmp_path)
    with open(root / "STATUS.tsv", "a") as fh: fh.write("2026-12-20T11:55Z\tfw\tb1\tstopped\tcancelled: stop\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    con = T.connect()   # a row an earlier version filed as a restart goes too
    con.execute("INSERT INTO failures (job, lane, ts, cause, detail, blame) VALUES ('b1','fw','2026-12-20T11:55Z','stopped_requeued','cancelled: stop','restart')")
    con.commit(); con.close()
    T.ingest_failures(NOW, LANES)
    con = sqlite3.connect(root / "telemetry.db")
    try: assert not con.execute("SELECT cause FROM failures WHERE detail LIKE 'cancelled%'").fetchall()
    finally: con.close()


def test_a_request_the_provider_cancelled_is_still_a_failure(tmp_path, monkeypatch):
    root = build(tmp_path)
    (root / "out" / "b1.fw.log").write_text("Error: request was cancelled\n")
    with open(root / "STATUS.tsv", "a") as fh: fh.write("2026-12-20T11:55Z\tfw\tb1\tfail rc=1\t-\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest_failures(NOW, LANES)
    con = sqlite3.connect(root / "telemetry.db")
    try: assert ("cancelled", "provider") in con.execute("SELECT cause, blame FROM failures WHERE job='b1'").fetchall()
    finally: con.close()


def test_box_group_id_and_setup_seconds_ingest_from_settings(tmp_path, monkeypatch):
    root = build(tmp_path)
    st = dt.datetime(2026, 12, 20, 11, 40, tzinfo=dt.timezone.utc)
    rec = {"started": st.timestamp(), "model_eff": "fireworks/x", "where_run": "agent37", "group_id": "box1", "setup_s": 42.5}
    (root / "out" / "box1.fw.json").write_text(json.dumps(rec))
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT group_id, setup_s FROM jobs WHERE job='box1'").fetchone() == ("box1", 42.5)
    finally:
        con.close()


def test_flat_patches_reach_moved_ingest(tmp_path, monkeypatch):
    """A patch on the moved module reaches its code: box_tokens, credit_lands and _study are read there."""
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    calls = []
    from swarm.core import telemetry_parse as P
    real_box, real_credit = P.box_tokens, T.credit_lands
    monkeypatch.setattr(P, "box_tokens", lambda *a, **k: calls.append("box") or None)
    monkeypatch.setattr(T, "credit_lands", lambda *a, **k: calls.append("credit") or 0)
    monkeypatch.setattr(telemetry_ingest, "rollup_day", lambda *a, **k: 0)
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    assert "box" in calls and "credit" in calls


def test_a_second_writer_succeeds_while_an_ingest_runs(tmp_path, monkeypatch):
    from swarm.core import task
    root = tmp_path
    for n in ("done", "out"):
        (root / n).mkdir()
    (root / "done" / "b1.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "STATUS.tsv").write_text("2026-12-20T11:00Z\tfw\tb1\tstart\n2026-12-20T11:05Z\tfw\tb1\tok\tcommits=1\t300s\tb1.fw.log\n")
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    monkeypatch.setattr(T, "credit_lands", lambda *a, **k: 0)
    monkeypatch.setattr(telemetry_ingest, "rollup_day", lambda *a, **k: 0)
    started, release = threading.Event(), threading.Event()
    def slow_box(*a, **k):
        started.set(); release.wait(5); return None
    from swarm.core import telemetry_parse as P
    monkeypatch.setattr(P, "box_tokens", slow_box)
    out = {}
    def run_ingest():
        try: out["n"] = T.ingest(NOW, LANES, db=root / "none.db")
        except Exception as e: out["err"] = e
    th = threading.Thread(target=run_ingest); th.start()
    try:
        assert started.wait(5)
        con = task.connect(root / "telemetry.db", timeout=0.5)
        try:
            con.execute("INSERT INTO task(id, state, step, created, changed) VALUES ('second','open','running','t','t')")
        finally: con.close()
        assert task.get_task(root / "telemetry.db", "second")["state"] == "open"
    finally:
        release.set(); th.join(5)
    assert "err" not in out and out.get("n") == 1, out


def test_success_needs_a_commit_or_a_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "rv-a.l.log").write_text("review\nVERDICT: land\n")
    (tmp_path / "out" / "rv-b.l.log").write_text("review without a line\n")
    row = lambda job, det: ["t", "l", job, "ok", det, "10s"]
    assert telemetry_ingest.status_success(row("a", "commits=1 sha=x")) is True
    assert telemetry_ingest.status_success(row("a", "no-change")) is False
    assert telemetry_ingest.status_success(row("rv-a", "no-change"), tmp_path) is True
    assert telemetry_ingest.status_success(row("rv-b", "commits=1 sha=x"), tmp_path) is False


def test_has_verdict_accepts_the_forms_the_review_parser_accepts():
    assert T.has_verdict("All read. VERDICT: land\n")
    assert T.has_verdict("\x1b[0mVERDICT: drop\n")
    assert T.has_verdict("## VERDICT: land\n")
    assert not T.has_verdict("x = 'verdict: land'\n")
    assert not T.has_verdict("\x1b[0m$ \x1b[0mcat old.md\nVERDICT: hold — then re-review.\n\x1b[0m\nAll three already on main.\n")
    assert T.has_verdict("\x1b[0m$ \x1b[0mcat old.md\nVERDICT: hold — then re-review.\n\x1b[0m\nVERDICT: land\n")


def test_ingest_survives_a_missing_study_checkout(tmp_path, monkeypatch):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)

    def gone():
        raise ImportError("no study")

    monkeypatch.setattr(telemetry_ingest, "_study", gone)
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    assert not (root / "TELEMETRY.log").exists() or "swarm_day" not in (root / "TELEMETRY.log").read_text(), "no study configured: nothing to say"
    monkeypatch.setattr(telemetry_ingest, "TOKEN_USAGE", tmp_path)
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    assert "swarm_day rollup skipped" in (root / "TELEMETRY.log").read_text()


def test_a_failed_account_check_never_stores_the_key(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "key").write_text("FIREWORKS_API_KEY=sekret\n")

    def boom(url, key):
        raise OSError(key)

    T.observe(NOW, {"fw": {"gateway": "fireworks", "model": "fireworks/x", "cap": 1, "key": str(tmp_path / "key")}}, boom)
    con = T.connect()
    assert con.execute("SELECT flag, value FROM account_flag").fetchall() == [("fetch_error", "OSError")]
    con.close()


def test_query_is_read_only_and_claude_tokens_ingest(tmp_path, monkeypatch):
    from swarm.core import telemetry_parse as P

    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, ended, ok) VALUES ('1','j1','fw','2026-12-20T10:00Z',1)")
    con.commit(); con.close()
    cols, rows = T.query("SELECT id, lane FROM jobs")
    assert cols == ["id", "lane"] and rows == [("1", "fw")]
    for bad in ("DELETE FROM jobs", f"ATTACH DATABASE '{tmp_path / 'x.db'}' AS x"):
        with pytest.raises(sqlite3.OperationalError):
            T.query(bad)
    pdir = tmp_path / "claude" / "proj-a"
    pdir.mkdir(parents=True)
    line = json.dumps({
        "type": "assistant", "timestamp": "2026-12-20T10:01:00Z", "sessionId": "s1", "cwd": "/w/j1",
        "message": {"id": "m1", "role": "assistant", "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 100, "output_tokens": 40,
                              "cache_read_input_tokens": 200, "cache_creation_input_tokens": 50}},
    })
    (pdir / "s1.jsonl").write_text(line + "\n" + line + "\n")   # duplicate message id deduped
    recs = P._claude_records(projects=tmp_path / "claude", max_age_d=9999)
    assert len(recs) == 1 and recs[0]["input_tokens"] == 100 and recs[0]["output_tokens"] == 40
    assert recs[0]["cache_read"] == 200 and recs[0]["cache_write"] == 50
    cti, cto, extra = P.claude_sums(recs)
    assert (cti, cto, extra["tok_cache_read"], extra["tok_cache_write"]) == (100, 40, 200, 50)


def test_a_failed_attempt_does_not_take_the_next_attempts_session():
    at = lambda m, s=0: dt.datetime(2026, 12, 20, 11, m, s, tzinfo=dt.timezone.utc)
    ev = [(at(0), "a", "j", "start", "", ""), (at(0), "a", "j", "fail rc=1", "", "2s"),
          (at(0), "b", "j", "start", "", ""), (at(20), "b", "j", "ok", "", "20m")]
    sess = {"j": [("s-win", at(0, 30).timestamp(), 0, 0, 0, {})]}
    claimed, got = set(), {}
    for job, lane, _own, st, t, _e, _det, _dur, _sn, nxt in telemetry_ingest._terminals(ev):
        got[lane] = [s[0] for s in telemetry_ingest._match_sessions(sess, job, lane, st, t, claimed, nxt)]
        claimed.update(got[lane])
    assert got == {"a": [], "b": ["s-win"]}


def test_failure_rows_record_parent_for_rq_and_retry_attempts(tmp_path, monkeypatch):
    root = tmp_path
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    for job in ("f1-rq", "f2-retry"):
        (root / "done" / f"{job}.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
        (root / "out" / f"{job}.fw.log").write_text("timeout\n")
    (root / "STATUS.tsv").write_text(
        "2026-12-20T11:30Z\tfw\tf1-rq\tstart\n"
        "2026-12-20T11:35Z\tfw\tf1-rq\tfail rc=124\tno-change\t300s\tf1-rq.fw.log\n"
        "2026-12-20T11:40Z\tfw\tf2-retry\tstart\n"
        "2026-12-20T11:45Z\tfw\tf2-retry\tfail rc=124\tno-change\t300s\tf2-retry.fw.log\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest_failures(NOW, LANES) == 2
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT job, parent FROM failures ORDER BY job").fetchall() == [("f1-rq", "f1"), ("f2-retry", "f2")]
    finally:
        con.close()


def test_repair_undated_keeps_a_row_whose_log_was_pruned(tmp_path, monkeypatch):
    root = build(tmp_path)
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write("11:50Z\tfw\tgone\tok\tno-change\t300s\tgone.fw.log\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    old_id = "gone|fw|2026-12-20T11:50Z"
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, ok) VALUES (?,?,?,1)", (old_id, "gone", "fw"))
    con.commit()
    con.close()
    assert not (root / "out" / "gone.fw.log").exists()
    T.ingest(NOW, LANES, db=root / "oc.db")
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT 1 FROM jobs WHERE id=?", (old_id,)).fetchone() == (1,)
    finally:
        con.close()


def test_box_failure_header_at_log_head_is_sandbox_error_only_without_job_output(tmp_path, monkeypatch):
    root = tmp_path
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    (root / "done" / "boxlong.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "out" / "boxlong.fw.log").write_text("sandbox devin dev-9 rc=1\n" + "output line\n" * 1000)
    (root / "out" / "boxquota.fw.log").write_text("sandbox devin dev-9 rc=1\n" + "output line\n" * 1000)
    (root / "STATUS.tsv").write_text(
        "2026-12-20T11:20Z\tfw\tboxhead\tstart\n"
        "2026-12-20T11:25Z\tfw\tboxhead\tfail rc=1\tcommits=0\t300s\tboxhead.fw.log\n"
        "2026-12-20T11:30Z\tfw\tboxlong\tstart\n"
        "2026-12-20T11:35Z\tfw\tboxlong\tquota\tno-change\t300s\tboxlong.fw.log\n")
    (root / "out" / "boxhead.fw.log").write_text("sandbox devin dev-9 rc=1\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest_failures(NOW, LANES) == 2
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT cause, blame FROM failures WHERE job='boxhead'").fetchone() == ("sandbox_error", "swarm")
        assert con.execute("SELECT cause, blame FROM failures WHERE job='boxlong'").fetchone() == ("billing_402", "provider")
    finally:
        con.close()


def test_a_second_ingest_over_old_rows_reads_no_sources(tmp_path, monkeypatch):
    """Late figure fills retry only while they can still succeed: a later pass over rows whose job ended
    long ago must not re-read sources for figures that never arrive."""
    root = tmp_path
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    (root / "done" / "latej.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    end = dt.datetime(2026, 12, 19, 10, 0, tzinfo=dt.timezone.utc)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%MZ")
    (root / "STATUS.tsv").write_text(
        f"{iso(end - dt.timedelta(minutes=10))}\tfw\tlatej\tstart\n"
        f"{iso(end)}\tfw\tlatej\tok\tcommits=1 sha=abc\t300s\tlatej.fw.log\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest(end + dt.timedelta(hours=1), LANES, db=root / "none.db")
    con = sqlite3.connect(root / "telemetry.db")
    try:
        assert con.execute("SELECT tokens_in IS NULL AND session_ids IS NULL FROM jobs WHERE job='latej'").fetchone()[0]
    finally:
        con.close()
    real = telemetry_ingest._collect_sources
    calls = []
    def counting(*a, **k):
        calls.append(1); return real(*a, **k)
    monkeypatch.setattr(telemetry_ingest, "_collect_sources", counting)
    T.ingest(end + dt.timedelta(hours=40), LANES, db=root / "none.db")
    assert not calls, "old rows with NULL figures must not re-read sources on a later pass"


def test_backfill_counts_trace_fill_writes_and_reports_them(tmp_path, monkeypatch):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "oc.db") == 5
    con = sqlite3.connect(root / "telemetry.db")
    try:
        con.execute("UPDATE jobs SET caller=NULL, repo='', brief_id='' WHERE job='b1'")
        con.commit()
    finally:
        con.close()
    rep = T.backfill(dry=False, root=root, db=root / "telemetry.db", ocdb=root / "oc.db", lanes=LANES, now=NOW)
    assert rep["trace_filled"] > 0
    assert rep["rows_changed"] >= rep["trace_filled"]


def test_a_token_only_pause_row_keeps_the_start_for_the_next_terminal():
    t0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    rows = list(telemetry_ingest._terminals([
        (t0, "L", "j", "start", "", 0),
        (t0 + dt.timedelta(minutes=1), "L", "j", "held", "offload blocked, needs host", 0),
        (t0 + dt.timedelta(minutes=2), "L", "j", "ok", "", 0),
    ]))
    held, ok = rows
    assert held[4] == t0 + dt.timedelta(minutes=1) and held[8] == [], "a pause row is not its own evidence"
    assert ok[2] and ok[3] == t0, "the later terminal still pairs with the held attempt's start"


def test_repair_undated_keeps_a_duplicate_old_row(tmp_path, monkeypatch):
    """f1223-11: the repair never deletes a job row, not even a duplicate old one whose re-dated id already exists."""
    root = build(tmp_path)
    with open(root / "STATUS.tsv", "a") as fh:
        fh.write("11:50Z\tfw\tdup\tok\tno-change\t300s\tdup.fw.log\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    log = root / "out" / "dup.fw.log"
    log.write_text("done\n")
    epoch = dt.datetime(2026, 12, 20, 11, 5, tzinfo=dt.timezone.utc).timestamp()
    os.utime(log, (epoch, epoch))
    old_id = "dup|fw|2026-12-20T11:50Z"
    new_id = "dup|fw|2026-12-20T11:05Z"
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, ok) VALUES (?,?,?,1)", (old_id, "dup", "fw"))
    con.execute("INSERT INTO jobs (id, job, lane, ok) VALUES (?,?,?,1)", (new_id, "dup", "fw"))
    con.commit()
    con.close()
    con = sqlite3.connect(root / "telemetry.db")
    try:
        telemetry_ingest._repair_undated(con, NOW)
        con.commit()
        left = con.execute("SELECT id FROM jobs ORDER BY id").fetchall()
    finally:
        con.close()
    assert sorted(x[0] for x in left) == sorted([old_id, new_id]), left


def test_trace_campaign_uses_each_attempts_own_headers(tmp_path, monkeypatch):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    briefs = {"b1": "campaign: original", "b1-retry": "campaign: retry",
              "b2": "Example only\ncampaign: quoted", "f1": "campaign: inferred\ncampaign_from: text"}
    for job, header in briefs.items():
        (root / "done" / f"{job}.md").write_text(f"cwd: /w\nlane: fw\n{header}\nfix it\n")
    with (root / "STATUS.tsv").open("a") as status:
        status.write("2026-12-20T11:55Z\tfw\tb1-retry\tok\tcommits=1\t60s\n")
    T.ingest(NOW, LANES, db=root / "oc.db")
    with sqlite3.connect(root / "telemetry.db") as con:
        campaigns = dict(con.execute("SELECT job, json_extract(prov, '$.campaign') FROM jobs"))
    assert {job: campaigns[job] for job in briefs} == {
        "b1": "original", "b1-retry": "retry", "b2": None, "f1": None}


def test_failures_ingest_skips_logs_of_plain_success(tmp_path, monkeypatch):
    root = build(tmp_path)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    seen = []
    orig_b, orig_tail = T.brief_text_at, T.routing.tail_bytes
    monkeypatch.setattr(T, "brief_text_at", lambda root_, job: seen.append(("brief", job)) or orig_b(root_, job))
    monkeypatch.setattr(T.routing, "tail_bytes", lambda path, n: seen.append(("log", pathlib.Path(path).name)) or orig_tail(path, n))
    assert T.ingest_failures(NOW, LANES) == 2
    touched = {x[1] for x in seen}
    assert {"b1", "rv-b1", "box1"}.isdisjoint(touched)
    assert {"b2", "f1"} <= {x for x in touched if x in ("b2", "f1")}
    assert {"b1.fw.log", "rv-b1.fw.log", "box1.fw.log"}.isdisjoint(touched)


def test_a_rate_limit_429_detail_carries_this_jobs_own_provider_limit(tmp_path, monkeypatch):
    root = build(tmp_path)
    (root / "out" / "b1.fw.log").write_text(
        'timestamp=a level=ERROR message="stream error" providerID=other modelID=other error.error="AI_APICallError: Too many concurrent requests for this model (limit: 2)."\n'
        'timestamp=b level=ERROR message="stream error" providerID=fireworks modelID=x error.error="AI_APICallError: Too many concurrent requests for this model (limit: 4)."\n')
    with open(root / "STATUS.tsv", "a") as fh: fh.write("2026-12-20T11:55Z\tfw\tb1\tfail rc=1\t-\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest_failures(NOW, LANES)
    con = sqlite3.connect(root / "telemetry.db")
    try:
        row = con.execute("SELECT detail FROM failures WHERE job='b1'").fetchone()
        assert row and row[0].startswith("Too many concurrent requests (limit: 4) |"), row
    finally:
        con.close()


def test_a_rate_limit_429_limit_of_zero_is_still_learned(tmp_path, monkeypatch):
    root = build(tmp_path)
    (root / "out" / "b1.fw.log").write_text(
        'timestamp=b level=ERROR message="stream error" providerID=fireworks modelID=x error.error="AI_APICallError: Too many concurrent requests for this model (limit: 0)."\n')
    with open(root / "STATUS.tsv", "a") as fh: fh.write("2026-12-20T11:55Z\tfw\tb1\tfail rc=1\t-\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    T.ingest_failures(NOW, LANES)
    con = sqlite3.connect(root / "telemetry.db")
    try:
        row = con.execute("SELECT detail FROM failures WHERE job='b1'").fetchone()
        assert row and row[0].startswith("Too many concurrent requests (limit: 0) |"), row
    finally:
        con.close()
