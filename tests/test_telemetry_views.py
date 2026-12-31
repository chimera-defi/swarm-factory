"""Read-only telemetry views and reports moved to swarm.core.telemetry_views: direct behaviour, the flat module's
re-export, and a patch on the flat module still reaching the moved code. Hermetic: a temp telemetry.db, no live state."""
import datetime as dt
import pathlib
import sqlite3
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry_export
from swarm.core import telemetry_views as V


def test_pure_helpers():
    assert V.success_sql() == "coalesce(jobs.success,jobs.ok)"
    assert V.success_sql("j") == "coalesce(j.success,j.ok)"
    assert V.provider_of("mine", {"provider": "acme", "gateway": "opencode"}) == "acme"   # what the config says first
    assert V.provider_of("mine", {"gateway": "opencode"}) == "opencode zen" and V.provider_of("mine", {"gateway": "acme"}) == "acme"
    assert V.provider_of("api-openai", {}) == "api-openai" and V.provider_of("-") == "unknown"   # a lane's name says nothing about who serves it
    assert V.model_key("prov/DeepSeek-V4.1-Flash") == "deepseek-v4.1-flash"
    assert V.model_key("") is None
    assert V.lineage_of("deepseek-v4.1-flash") == "family=deepseek-v4.1-flash"
    assert V.lineage_of("mystery-model") == "unconfirmed"
    assert V.model_of("haiku-model", "haiku") == "haiku-model"
    assert V._eff_ok(1, 1, "build", None) is True
    assert V._eff_ok(0, 1, "build", "noop") is False               # ok no-change build is not a success
    assert V._eff_ok(1, 1, "build", "restart") is False
    assert V._eff_ok(1, 1, "build", "restart_stopped") is False
    assert V._eff_ok(1, 1, "build", "stopped_requeued") is False
    assert V._class_of("rb-x", "build") == "rebase"
    assert V._class_of("rv-1", "review") == "review"
    assert V.class_sql().startswith("CASE WHEN jobs.job LIKE 'rb-%'")
    assert V._p90(list(range(1, 11))) == 9
    assert V._p90([]) is None
    assert V.TOKEN_CLASSES == ("build", "rebase", "review")


def test_moved_reports_read_a_temp_db_and_flat_module_reexports():
    from swarm.core import telemetry as T
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d); old = T.ROOT
        T.ROOT = root
        try:
            con = T.connect()
            now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
            iso = lambda m=0: (now - dt.timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%MZ")
            def add(rid, brief, no, success, cause, prov="fw", lane="fw", ti=1000, to=500, landed=0):
                con.execute("INSERT INTO jobs (id,job,lane,provider_key,brief_id,attempt_no,success,ok,fail_cause,brief_type,ended,dur_s,tokens_in,tokens_out,landed) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (rid, rid, lane, prov, brief, no, success, success, cause, "build", iso(5), 60, ti, to, landed))
            add("a1", "A", 1, 0, "timeout")             # replaced by a2 -> waiting in a lone attempt view, replaced here
            add("a2", "A", 2, 1, None)                  # complete
            add("b1", "B", 1, 0, "noop")                # finished without work -> not done
            add("c1", "C", 1, None, "restart_stopped")   # killed by a restart -> waiting
            con.commit()
            split = V.results_split(con, iso(60))
            assert split["total"] == {"complete": 1, "waiting": 1, "replaced": 1, "not done": 1, "n": 4}, split
            assert V.results_split(con, iso(60), lane="fw")["total"]["n"] == 4
            lr = V.lane_rows(con, now, 24)["fw"]
            assert lr["jobs"] == 4 and lr["ok_n"] == 1
            assert V.coverage_alarms(con) == {}          # no 24h lane with an unexplained null
            fails = lambda: sum(r["count"] for r in V.failure_rows(con, now, hours=24, lanes={}))
            before = fails()
            con.execute("INSERT INTO jobs (id,job,lane,ok,success,brief_type,ended) VALUES ('r','rb-clean','fw',1,0,'build',?)", (iso(5),))
            assert before and fails() == before   # a rebase with nothing to do is not a failure
            con.rollback()
            assert V.model_provider_rows(con, now, hours=24, lanes={}) != []
            assert isinstance(V.lane_times_outcome(con, "fw", now, 24), str)
            # the flat module re-exports every moved name for its callers (run.py, pulse.py, ops_loop.py)
            assert T.results_split is V.results_split and T.lane_rows is V.lane_rows
            assert T.failure_rows is V.failure_rows and T.model_provider_rows is V.model_provider_rows
            assert T.coverage_alarms is V.coverage_alarms and T.success_sql is V.success_sql
            con.close()
        finally:
            T.ROOT = old


def _lane_table_db():
    from swarm.core import telemetry as T
    con = sqlite3.connect(":memory:")
    con.executescript(T.SCHEMA); con.executescript(T.FAIL_SCHEMA)
    now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
    def job(lane, ts, ok, cause=None, ti=1000, to=500, landed=0):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok,fail_cause,tokens_in,tokens_out,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"{lane}|{ts}", f"j-{ts}", lane, "work", "build", ts, ok, cause, ti, to, landed))
    job("vercel", "2026-12-21T10:00Z", 1, landed=1)          # ok, landed
    job("vercel", "2026-12-21T11:30Z", 0, "timeout")         # failed
    job("vercel", "2026-12-21T11:31Z", 0, "restart_stopped")  # restart kill, apart in fail%
    job("omp", "2026-12-21T11:00Z", 0, "quota")              # failed lane with a stopped_requeued receipt
    con.execute("INSERT INTO failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head) VALUES ('x','omp','m','2026-12-21T11:00Z','stopped_requeued','d','b','s','r',10,'build','work',0,1,NULL,'restart','h')")
    con.commit()
    return con, now


def test_lane_rows_split_and_apart():
    from swarm.core import telemetry as T
    con, now = _lane_table_db()
    try:
        t = T.lane_rows(con, now, 24)
        v = t["vercel"]
        assert (v["jobs"], v["ok_n"], v["failed_n"]) == (3, 1, 2)          # FAILED = jobs.ok=0
        assert "restart_stopped:1" in v["causes"] and "timeout:1" in v["causes"]  # split by fail_cause
        assert v["stopped_rq"] == 0
        assert v["fail_pct"] == 50.0                                       # restart kill out of base and numerator
        assert v["ktok_ok"] == 1.5 and v["ktok_land"] == 1.5               # ktokens per ok / per LANDED job
        assert t["omp"]["stopped_rq"] == 1                                  # restart-blamed stopped_requeued shown apart
        assert t["omp"]["fail_pct"] == 100.0
    finally:
        con.close()


def test_lane_rows_token_classes_and_missing_share():
    from swarm.core import telemetry as T
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(T.SCHEMA); con.executescript(T.FAIL_SCHEMA)
        now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
        def job(jid, bt, ti, to, landed=1):
            con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok,tokens_in,tokens_out,landed) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (jid, jid, "omp", "rv" if jid.startswith("rv-") else "work", bt, "2026-12-21T11:00Z", 1, ti, to, landed))
        job("b1", "build", 1000, 500)
        job("rb-1", "build", 800, 100)                 # rb-* is rebase even with brief_type build
        job("rv-1", "review", 300, 200)
        job("b2", "build", None, None, landed=0)       # no token data
        con.commit()
        v = T.lane_rows(con, now, 24)["omp"]
        assert (v["landed_build"], v["landed_rebase"], v["landed_review"]) == (1, 1, 1)
        assert (v["ktok_land_build"], v["ktok_land_rebase"], v["ktok_land_review"]) == (1.5, 0.9, 0.5)
        assert v["notok_n"] == 1 and v["notok_pct"] == 25.0
    finally:
        con.close()


def test_lane_target_default_and_override():
    from swarm.core import telemetry as T
    assert T.lane_target({}, "vercel") == 0.5                            # default 50% of the plan window
    assert T.lane_target({"lanes": {"vercel": {"quota_target": 0.3}}}, "vercel") == 0.3
    assert T.lane_target({"quota_target": 25}, "vercel") == 0.25


def test_the_public_export_carries_no_ids_paths_or_balances(tmp_path, monkeypatch):
    import json
    from swarm.core import telemetry as T   # the export reads its lanes and db through the telemetry module
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": {"fireworks": {"model": "fireworks/auto", "gateway": "fireworks", "cap": 1}}}))
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    at = T.iso(now - dt.timedelta(minutes=5))
    con = T.connect()
    con.execute("INSERT INTO jobs (id, job, lane, ended, ok, success, provider_key, model_key, repo, session_ids) VALUES "
                "('secret-id','secret-job','fireworks',?,1,1,'fireworks','m','/srv/u/secret-repo','secret-session')", (at,))
    con.execute("INSERT INTO jobs (id, job, lane, ended, ok, model_key) VALUES ('n','n','fireworks',?,1,'/srv/u/secret-repo/m.gguf')", (at,))
    con.execute("INSERT INTO meter (ts, lane, window, used_frac, spend) VALUES (?,'fireworks','monthly',0.4217,12.3456)", (at,))
    con.execute("INSERT INTO account_flag (ts, lane, flag, value) VALUES (?,'fireworks','balance','SECRET_BALANCE')", (at,))
    con.commit()
    con.close()
    data = telemetry_export.export(hours=48, now=now)
    assert any(r["jobs"] for r in data["rows"]), data["rows"]
    text = json.dumps(data)
    for bad in ("secret-id", "secret-job", "secret-repo", "/srv/u", "secret-session", "SECRET_BALANCE", "0.4217", "12.3456"):
        assert bad not in text, bad


def test_export_carries_speed_settings_where_run_and_speed_basis(tmp_path, monkeypatch):
    import json
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": {"fireworks": {"model": "fireworks/auto", "gateway": "fireworks", "cap": 1}}}))
    now = dt.datetime.now(dt.timezone.utc).replace(second=0, microsecond=0)
    at = T.iso(now - dt.timedelta(minutes=5))
    con = T.connect()
    for jid, wr, sb in (("a", "host", "msg_net"), ("b", "box", None)):
        con.execute("INSERT INTO jobs (id, job, lane, ended, ok, success, provider_key, model_key, effort, fast, boost, where_run, speed_basis, brief_type) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (jid, jid, "fireworks", at, 1, 1, "fireworks", "m", "high", 1, 0, wr, sb, "build"))
    con.commit()
    con.close()
    data = telemetry_export.export(hours=48, now=now)
    det = [r for r in data["rows"] if not r["rollup"]]
    assert len(det) == 2 and {(r["where_run"], r["speed_basis"]) for r in det} == {("host", "msg_net"), ("box", None)}, det
    box = next(r for r in det if r["where_run"] == "box")
    assert box["speed_basis"] is None and box["null_reasons"]["speed_basis"] == "speed basis not recorded", box
    roll = next(r for r in data["rows"] if r["rollup"])
    assert roll["where_run"] is None and roll["null_reasons"]["where_run"] == "provider roll-up (no single value)", roll


def test_failures_report_skips_restart_kills(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.timezone.utc)
    ts = T.iso(now - dt.timedelta(minutes=5))
    con = T.connect()
    for i in range(3):
        con.execute("INSERT INTO failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"r{i}", "fw", "m", ts, "stopped_requeued", "restart", f"b{i}", "s", "r", 10, "build", "work", 0, 1, None, "restart", ""))
    for i in range(2):
        con.execute("INSERT INTO failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"t{i}", "fw", "m", ts, "timeout", "slow", f"c{i}", "s", "r", 10, "build", "work", 0, 1, None, "lane", ""))
    con.commit(); con.close()
    out = T.failures_report(now=now, days=7, limit=15)
    assert "timeout\tlane\t2" in out and "stopped_requeued" not in out, out


def test_token_coverage_alarms_watch_every_token_column(tmp_path, monkeypatch):
    """Every token column a job must record is watched: cache write and reasoning join fresh/cache read/output."""
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    ts = T.iso(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5))
    con = T.connect()
    for i in range(12):
        con.execute("INSERT INTO jobs (id,job,lane,provider_key,brief_id,attempt_no,success,ok,fail_cause,brief_type,ended,dur_s,"
                    "effort,head_sha,tok_output,gen_s,cost_usd,cost_source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"t{i}", f"t{i}", "zenpay", "zen", f"b{i}", 1, 1, 1, None, "build", ts, 60,
                     "medium", "h", 5, 1.0, 0.1, "estimated"))
    con.commit(); con.close()
    con = T.connect(ro=True)
    try:
        alarms = V.coverage_alarms(con)
        text = "; ".join(alarms.values())
        for col in ("tok_in_fresh", "tok_cache_read", "tok_cache_write", "tok_reasoning"):
            assert col in text, (col, alarms)
        assert "tok_output" not in text
    finally:
        con.close()


def test_thinking_from_options_reasoning_effort_and_stats_lever(tmp_path, monkeypatch):
    """A lane's options.reasoningEffort is its thinking level, recorded per job and shown by the stats view."""
    import json
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    lanes = {"deepseek": {"tool": "opencode", "model": "opencode/deepseek-v4.1-flash", "options": {"reasoningEffort": "low"}},
             "prime": {"tool": "opencode", "model": "prime/x", "variant": "high"},
             "devin": {"tool": "devin", "model": "swe-2-1-max"}}
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": lanes}))
    assert T.thinking_level(lanes["deepseek"], None, lanes["deepseek"]["model"]) == "low"
    assert T.thinking_level(lanes["prime"], "high", lanes["prime"]["model"]) == "high"
    assert T.thinking_level(lanes["devin"], None, "swe-2-1-max") == "max"
    assert T.thinking_level({"model": "m/m"}) == T.THINK_DEFAULT
    now = dt.datetime.now(dt.timezone.utc)
    ts = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%MZ")
    jid = f"j1|deepseek|{ts}"
    con = T.connect()
    con.execute("INSERT INTO jobs (id,job,lane,model,ended,ok,success,brief_type) VALUES (?,?,?,?,?,?,?,?)",
                (jid, "j1", "deepseek", "opencode/deepseek-v4.1-flash", ts, 1, 1, "build"))
    con.execute("INSERT INTO job_settings (id,job,lane,started,model_eff,variant,speed,boost,where_run) VALUES (?,?,?,?,'opencode/deepseek-v4.1-flash',NULL,NULL,0,'host')",
                (jid, "j1", "deepseek", ts))
    con.commit()
    T.fill(con, lanes, [jid], live=True)
    assert con.execute("SELECT effort FROM jobs WHERE id=?", (jid,)).fetchone()[0] == "low"
    rows = con.execute("SELECT value FROM settings_summary WHERE win='24h' AND lane='deepseek' AND lever='thinking'").fetchall()
    assert rows == [("low",)], rows
    con.close()


def test_failure_rows_reads_config_rules_once_not_per_job(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    old = T.ROOT
    T.ROOT = tmp_path
    try:
        con = T.connect()
        now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
        ended = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%MZ")
        for i in range(100):
            con.execute("INSERT INTO jobs (id,job,lane,provider_key,model_key,model,success,ok,fail_cause,brief_type,ended) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)", (f"id{i}", f"job{i}", "fw", None, None, f"prov/Model{i % 3}", 0, 0, "timeout", "build", ended))
        con.commit()
        reads = []
        orig = V._setting

        def counted(key):
            reads.append(key)
            return orig(key)

        monkeypatch.setattr(V, "_setting", counted)
        got = V.failure_rows(con, now, hours=24, lanes={})
        assert got and sum(r["count"] for r in got) == 100
        assert len(reads) <= 6, reads   # the naming rules are cached per call, not read per job row
        con.close()
    finally:
        T.ROOT = old


def test_failure_rows_job_keys_keep_the_first_row_even_when_it_ended_before_the_window(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    old = T.ROOT
    T.ROOT = tmp_path
    try:
        con = T.connect()
        now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
        old_ended = (now - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%MZ")
        ended = (now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%MZ")
        con.execute("INSERT INTO jobs (id,job,lane,provider_key,model_key,model,success,ok,fail_cause,brief_type,ended) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("old", "shared", "alpha", "oldprov", "oldmodel", "old/model", 1, 1, None, "build", old_ended))
        con.execute("INSERT INTO jobs (id,job,lane,provider_key,model_key,model,success,ok,fail_cause,brief_type,ended) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", ("new", "shared", "beta", None, None, "prov/NewModel", 0, 0, "timeout", "build", ended))
        con.commit()
        got = V.failure_rows(con, now, hours=24, lanes={})
        assert [(r["provider"], r["model"]) for r in got] == [("oldprov", "oldmodel")], got
        con.close()
    finally:
        T.ROOT = old
