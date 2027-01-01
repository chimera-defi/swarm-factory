# merged from test_telemetry_927.py
"""Tool log usage markers, read-only sar history ingest and the pulse box table (fakes only, no network)."""
import datetime as dt, json, pathlib, sqlite3, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from swarm.addons import pulse as P
from swarm.core import telemetry as T

NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
SAMPLE_SAR = """Linux 6.1.0 (buildhost) \t12/26/2026 \t_x86_64_\t(8 CPU)

10:10:01 AM     LINUX RESTART\t(8 CPU)

10:10:01 AM     runq-sz  plist-sz   ldavg-1   ldavg-5  ldavg-15   blocked
10:10:01 AM           1        10      0.50      0.40      0.30         0

10:10:01 AM     CPU     %user     %nice   %system   %iowait    %steal     %idle
10:10:01 AM     all      5.00      0.00      2.00      1.00      0.00     92.00

10:10:01 AM kbmemfree   kbavail kbmemused  %memused kbbuffers  kbcached  kbcommit   %commit
10:10:01 AM      1000      2000      3000     25.00         0         0         0         0

10:10:01 AM       DEV       tps     rkB/s     wkB/s   areq-sz    aqu-sz     await     svctm     %util
10:10:01 AM       sda      5.00      0.00      0.00      0.00      0.00      0.00      0.00     10.00
10:10:01 AM      null      0.00      0.00      0.00      0.00      0.00      0.00      0.00      0.00

10:10:01 AM FILESYSTEM       MBfsfree       MBfsused    %fsused        %ufsused
10:10:01 AM   /dev/sda1      1000        3000     75.00     80.00
"""


def test_tool_logs_and_sar_history_ingest(tmp_path, monkeypatch):
    for n in ("done", "out", "taken", "queue", "work"):
        (tmp_path / n).mkdir()
    lanes = {"ham": {"tool": "hamster", "model": "particle-ai/particle-1", "gateway": "hamster", "billing": "payg", "cap": 1},
             "devinhaiku": {"tool": "devin", "model": "haiku", "gateway": "devin", "cap": 1}}
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (tmp_path / "done" / "h1.md").write_text("cwd: /w\nlane: ham\nfix it\n")
    (tmp_path / "done" / "d1.md").write_text("cwd: /w\nlane: devinhaiku\nfix it\n")
    (tmp_path / "STATUS.tsv").write_text(
        "2026-12-26T10:00Z\tham\th1\tstart\n2026-12-26T10:05Z\tham\th1\tok\tcommits=1\t300s\th1.ham.log\n"
        "2026-12-26T10:00Z\tdevinhaiku\td1\tstart\n2026-12-26T10:05Z\tdevinhaiku\td1\tok\tcommits=1\t300s\td1.devinhaiku.log\n")
    (tmp_path / "out" / "h1.ham.log").write_text("done\nhamster: wall=42s spent=$0.0123 balance=$4.00 model=particle-ai/particle-1 prompt_bytes=4000 answer_bytes=800\n")
    (tmp_path / "out" / "d1.devinhaiku.log").write_text("done\n")
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    T.ingest(NOW, lanes, db=tmp_path / "none.db")
    con = T.connect()
    try:
        h = con.execute("SELECT cost_usd, cost_source, model_res, tokens_in, tokens_out, tps, tool_calls, usage_note FROM jobs WHERE job='h1'").fetchone()
        assert h[:3] == (0.0123, "reported", "particle-ai/particle-1"), h
        assert h[3:7] == (None, None, None, None), h
        assert h[7].startswith("unsupported: hamster") and "tokens,tps,tool_calls" in h[7] and h[7].endswith("estimated text only in=1000 out=200"), h
        d = con.execute("SELECT tokens_in, tokens_out, tps, tool_calls, usage_note FROM jobs WHERE job='d1'").fetchone()
        assert d[:4] == (None, None, None, None), d
        assert d[4] == "no-data: no Devin session transcript matched this job", d
        con.execute("INSERT INTO jobs (id, job, lane, started, ended, ok, success) VALUES ('x','x','ham','2026-12-26T10:05Z','2026-12-26T10:20Z',1,1)")
        con.commit()
    finally:
        con.close()
    sar = tmp_path / "sysstat"; sar.mkdir(); (sar / "sa26").write_text("")
    assert T.ingest_host(sar_dir=sar, runner=lambda args: SAMPLE_SAR) == 1
    con = T.connect()
    try:
        row = con.execute("SELECT load1, load5, load15, cpu_pct, mem_pct, disk_pct, disk_io_pct, slots_used FROM host_meter").fetchone()
        assert row == (0.5, 0.4, 0.3, 8.0, 25.0, 75.0, 10.0, 1), row
        assert T.ingest_host(sar_dir=sar, runner=lambda args: SAMPLE_SAR) == 0
    finally:
        con.close()
    assert T.ingest_host(sar_dir=tmp_path / "absent") == 0


def test_pulse_box_table_compares_providers_and_keeps_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        rows = [
            ("a1", "j1", "a", "agent37", "box", 1, 1, 10.0, None, None, 2048, 12.0, 50.0, 0.02, None, "2026-12-26T11:00Z"),
            ("a2", "j2", "a", "agent37", "box", 0, 0, 20.0, None, None, 4096, 20.0, None, None, "sandbox_error", "2026-12-26T11:00Z"),
            ("s1", "j3", "s", "ssh", "box", 1, 0, 6.0, 1024, 3.0, None, None, 20.0, 0.01, None, "2026-12-26T11:00Z"),
            ("h1", "j4", "ham", None, "host", 1, 1, 12.0, None, None, None, None, None, 0.05, None, "2026-12-26T11:00Z"),
        ]
        for r in rows:
            con.execute("INSERT INTO jobs (id, job, lane, box_provider, where_run, ok, landed, dur_s, mem_peak_kb, cpu_s, box_mem_peak_kb, box_cpu_s, tps, cost_usd, fail_cause, ended) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
        con.execute("INSERT INTO lane_hist (lane, ts, tool) VALUES ('ham', '2026-12-26T00:00Z', 'hamster')")
        con.execute("INSERT INTO failures (job, lane, ts, cause, detail, blame) VALUES ('j2','a','2026-12-26T11:00Z','sandbox_error','snapshot setup failed','swarm')")
        con.commit()
        bt = P.box_table(con, {"lanes": {"ham": {"tool": "hamster"}}}, NOW, 24)
        assert bt["agent37"]["jobs"] == 2 and bt["agent37"]["ok"] == 1 and bt["agent37"]["setup_fail"] == 1
        assert bt["agent37"]["tps"] == 50.0 and bt["agent37"]["mem_mb"] == 3.0
        assert bt["ssh"]["landed"] == 0 and bt["ssh"]["cpu_s"] == 3.0 and bt["ssh"]["mem_mb"] == 1.0
        assert bt["hamster"]["jobs"] == 1 and bt["hamster"]["cost_per_job"] == 0.05
        assert bt["hamster"]["tps"] is None and bt["hamster"]["cpu_s"] is None, "unknown stays unknown"
        assert "tokens not reported" not in "\n".join(P.box_table_lines(bt, 24))
        con.execute("UPDATE jobs SET usage_note='unsupported: x; estimated text only in=1000 out=200' WHERE id='h1'")
        bt = P.box_table(con, {"lanes": {"ham": {"tool": "hamster"}}}, NOW, 24)
        lines = "\n".join(P.box_table_lines(bt, 24))
        assert "tokens not reported by hamster" in lines and "about 1000 in, 200 out" in lines
        assert "box table" in lines and "hamster" in lines and "unknown" in lines
        con.execute("UPDATE jobs SET box_provider='custom' WHERE id='s1'")
        con.execute("UPDATE jobs SET box_provider='docker' WHERE id='a1'")
        bt = P.box_table(con, {"sandbox": {"provider": ["custom"]}}, NOW)
        assert bt["custom"]["jobs"] == bt["docker"]["jobs"] == 1
    finally:
        con.close()


def test_box_calls_survive_late_ingest_and_render(tmp_path, monkeypatch, capsys):
    from swarm.boxes import agent37, hamster
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    lanes = {"fw": {"model": "fireworks/x"}, "ham": {"tool": "hamster"}}
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": lanes}))
    out = tmp_path / "out"
    out.mkdir()
    t0 = int(NOW.replace(hour=10).timestamp())
    db = tmp_path / ".local/share/opencode/opencode.db"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.executescript(f"""
        CREATE TABLE session(id,time_created,tokens_input,tokens_output,tokens_reasoning,tokens_cache_read,tokens_cache_write);
        INSERT INTO session VALUES ('s',{t0 * 1000},10,4,0,0,0);
        CREATE TABLE part(session_id,data);
        INSERT INTO part VALUES ('s','{{"type":"tool"}}'),('s','{{"type":"text"}}'),('old','{{"type":"tool"}}');
    """)
    con.close()
    monkeypatch.setattr(sys, "argv", ["box", str(t0)])
    exec(agent37.BOX_TOKENS, {})
    line = capsys.readouterr().out
    assert "tool_calls=1" in line
    monkeypatch.setattr(hamster, "balance", lambda call: 2.0)
    monkeypatch.setattr(hamster, "call", lambda *args: {"status": "completed", "result": {"text": "done", "usage": {"toolCalls": 0}}})
    assert hamster.main(["test"]) == 0
    (out / "h.ham.log").write_text(capsys.readouterr().out)
    (tmp_path / "STATUS.tsv").write_text(
        "2026-12-26T10:00Z\tfw\tb\tstart\n2026-12-26T10:04Z\tfw\tb\tsandbox\tssh\tbox-1\trc=0\n2026-12-26T10:05Z\tfw\tb\tok\tcommits=1\t300s\tb.fw.log\n"
        "2026-12-26T10:00Z\tham\th\tstart\n2026-12-26T10:05Z\tham\th\tok\tcommits=1\t300s\th.ham.log\n")
    (out / "b.fw.json").write_text(json.dumps({"started": t0, "box_provider": "ssh", "where_run": "box"}))
    T.ingest(NOW, lanes, db=tmp_path / "missing")
    (out / "b.fw.log").write_text("sandbox ssh box-1 rc=0\n" + line)
    T.ingest(NOW, lanes, db=tmp_path / "missing")
    con = T.connect()
    try:
        assert con.execute("SELECT job,tool_calls FROM jobs ORDER BY job").fetchall() == [("b", 1), ("h", 0)]
        bt = P.box_table(con, {"lanes": lanes}, NOW)
        assert [bt[p]["tool_calls"] for p in ("agent37", "ssh", "hamster")] == [None, 1, 0]
        lines = P.box_table_lines(bt, 24)
        assert "tool_calls" in lines[0] and lines[1].split()[-3] == "1" and lines[2].split()[-3] == "0" and not any(l.startswith("agent37") for l in lines), "a sandbox that ran nothing has no line"
    finally:
        con.close()


def test_ops_ingests_before_stalled_landing(tmp_path, monkeypatch):
    from swarm import ops_loop
    import pytest
    monkeypatch.setattr(ops_loop, "ROOT", tmp_path)
    monkeypatch.setattr(ops_loop, "put", lambda *args: None)
    seen = []

    def guard(st, duty, day):
        if duty is ops_loop.landing:
            raise TimeoutError("landing stalled")
        seen.append(duty)

    monkeypatch.setitem(vars(ops_loop), "guard_duty", guard)   # setattr would write it through to the module it came from
    with pytest.raises(TimeoutError, match="landing stalled"):
        ops_loop.main()
    tick = next(d for d in ops_loop.duties() if d.__name__ == "telemetry_tick")
    assert seen.count(tick) == 1


def test_hamster_token_estimate_and_measured_reply_never_mixed():
    from swarm.app import tools
    from swarm.core import telemetry_parse as TP
    closing = sys.modules[type(tools.of("hamster")).__module__].closing
    est = "done\nhamster: wall=42s spent=$0.01 balance=$4.00 model=particle-ai/particle-1 tool_calls=2 tokens~est=77\n"
    h = closing(est)
    assert h["tokens_est"] == 77 and h["tool_calls"] == 2 and h.get("tokens_in") is None and h.get("tokens_out") is None
    vals = TP.tool_log_vals("hamster", est, "ham")
    assert vals["tokens_est"] == 77 and vals.get("tokens_in") is None and "tps" not in vals
    note = vals["usage_note"]
    assert note.startswith("estimated: hamster/ham") and "never mixed with measured totals" in note and "; no tps" in note
    meas = "done\nhamster: wall=42s spent=$0.01 balance=$4.00 model=m tokens=in=5 out=7\n"
    h = closing(meas)
    assert (h["tokens_in"], h["tokens_out"]) == (5, 7) and h.get("tokens_est") is None
    vals = TP.tool_log_vals("hamster", meas, "ham")
    assert (vals["tokens_in"], vals["tokens_out"]) == (5, 7)
    assert "estimated" not in vals["usage_note"] and "no tps,tool_calls" in vals["usage_note"]
    zero = "hamster: wall=1s spent=$0 balance=$4.00 model=m tokens=in=0 out=0\n"
    h = closing(zero)
    assert (h["tokens_in"], h["tokens_out"]) == (0, 0)
    old = "hamster: wall=42s spent=$0.01 balance=$4.00 model=m\n"
    vals = TP.tool_log_vals("hamster", old, "ham")
    assert vals.get("tokens_est") is None and vals["usage_note"].startswith("unsupported: hamster")


def test_local_opencode_session_tool_calls_recorded(tmp_path, monkeypatch):
    for n in ("done", "out", "taken", "queue", "work"): (tmp_path / n).mkdir()
    lanes = {"vc": {"model": "vercel/x", "gateway": "vercel", "cap": 1}}
    (tmp_path / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (tmp_path / "done" / "ld.md").write_text("cwd: /w\nlane: vc\nfix it\n")
    (tmp_path / "STATUS.tsv").write_text("2026-12-26T10:00Z\tvc\tld\tstart\n2026-12-26T10:05Z\tvc\tld\tok\tcommits=1\t300s\tld.vc.log\n")
    t0 = int(NOW.replace(hour=10).timestamp() * 1000)
    db = tmp_path / "oc.db"
    con = sqlite3.connect(db)
    con.executescript(f"""
        CREATE TABLE session (id TEXT, directory TEXT, time_created INTEGER, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, cost REAL);
        CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (session_id TEXT, data TEXT);
        INSERT INTO session VALUES ('mine', '{tmp_path / "work" / "ld"}', {t0 + 60000}, 10, 4, 0, 0.0);
        INSERT INTO session VALUES ('other', '{tmp_path / "work" / "else"}', {t0 + 60000}, 10, 4, 0, 0.0);
        INSERT INTO part VALUES ('mine','{{"type":"tool"}}'),('mine','{{"type":"tool"}}'),('mine','{{"type":"text"}}'),('other','{{"type":"tool"}}');
    """)
    con.commit(); con.close()
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", tmp_path / "routing.json")
    T.ingest(NOW, lanes, db=db)
    con = T.connect()
    try:
        assert con.execute("SELECT session_ids, tool_calls FROM jobs WHERE job='ld'").fetchone() == ("mine", 2)
    finally:
        con.close()


def test_box_fill_records_provider_on_stopped_restart_row(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "ROOT", tmp_path)
    for n in ("done", "out", "taken", "queue", "work"):
        (tmp_path / n).mkdir()
    (tmp_path / "STATUS.tsv").write_text(
        "2026-12-26T11:00Z\tfw\tb1\tstart\n"
        "2026-12-26T11:05Z\tfw\tb1\tstopped\trequeued\tsaved: none box=box-9 provider=ssh\n")
    con = T.connect()
    try:
        con.execute("INSERT INTO jobs (id, job, lane, ended, where_run) VALUES ('b1','b1','fw','2026-12-26T11:05Z','box')")
        con.commit()
        assert T.box_fill(con, NOW) == 1
        assert con.execute("SELECT box_provider, box_id FROM jobs WHERE id='b1'").fetchone() == ("ssh", "box-9")
    finally:
        con.close()
