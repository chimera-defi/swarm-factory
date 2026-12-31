"""swarm top: stops come first, every section renders, and one unreadable or empty source does not blank the screen."""
import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

from swarm import cli
from swarm.addons import top


def test_reasons_group_into_a_few_words():
    assert top.short_reason("quota window: meter 93% used") == "out of quota"
    assert top.short_reason("degraded: weekly quota used up") == "out of quota"
    assert top.short_reason("quota window hold until 12-28 09:09Z") == "held until 09:09Z"
    assert top.short_reason("tuner 2->0 (by hand)") == "by hand"
    assert top.short_reason("parked (provider park 30m)") == "parked"


def test_top_of_an_empty_swarm(tmp_path, monkeypatch, capsys):
    for d in ("queue", "taken", "done", "live"):
        (tmp_path / d).mkdir()
    (tmp_path / "DRAIN").write_text("")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setitem(top.PULSE, "ROOT", tmp_path)
    monkeypatch.setattr(top, "service_state", lambda unit: "inactive")
    monkeypatch.setattr(cli._telemetry, "ROOT", tmp_path)
    cli._telemetry.connect().close()
    d = top.collect(root=tmp_path, extra_stops=["", "held: a test hold"])
    assert d["stops"][0].endswith("is inactive: nothing starts")
    assert d["stops"][1] == "held: a test hold"
    assert d["running"] == 0 and d["queued"] == 0 and d["jobs_24h"] == 0
    json.dumps(d)
    text = top.render(d, width=100)
    titles = [l.split()[0] for l in text.splitlines() if l[:1].isupper()]
    assert titles == ["SWARM", "STOPS", "RUNNING", "PULSE", "LANES", "SERVERS", "LANDING", "BACKFILL", "EVALS"]
    assert max(map(len, text.splitlines()[:2] + text.splitlines()[3:])) <= 100
    assert "\x1b" not in text and "\x1b[1m" in top.render(d, color=True)


def test_a_hold_stops_a_lane_with_cap_and_a_broken_reading_is_no_reading():
    d = dict(queued=0, lanes={}, landing=dict(needs_owner=0, holds=[]), servers=dict(job_server=None, job_server_expected=True))
    got = top.stops(d, routed=[dict(lane="a", cap=5, reason="quota window hold until 12-28 09:09Z")], stalled=[], done={}, unit="u", service="active",
                    halted=False, drain=False, undeployed=0, unrecorded=0, idle={}, stuck=0, extra=[])
    assert got == ["lanes held until: 09:09Z a", "job server: no reading"]
    now = dt.datetime.now(dt.timezone.utc)
    for seen in (None, {}, {"at": None}, dict(at=0, load15=None, cores=1, mem=1, disk_used=1)):
        assert top._job_server(seen, now) is None
    assert top._job_server(dict(at=now.timestamp(), load15=1, cores=2, mem=3, disk_used=4), now)["age_min"] == 0


def test_waiting_work_and_holds_are_stops():
    d = dict(queued=3, lanes={"a": dict(cap=1)}, landing=dict(needs_owner=2, holds=[
        dict(repo="app", owner="o", why="review first", branches=["x"]), dict(repo="app", owner="o", why="other", branches=["y"]),
        dict(repo="idle", owner="o", why="nothing waits", branches=[])]), servers=dict(job_server=None, job_server_expected=False))
    routed = [dict(lane="b", cap=0, reason="tuner 2->0 (by hand)"), dict(lane="c", cap=0, reason="tuner 1->0 (by hand)"), dict(lane="a", cap=1, reason="x")]
    got = top.stops(d, routed=routed, stalled=[dict(id="j", lane="a", age_min=20)], done=dict(n=2, after_h=6), unit="u", service="active", halted=True, drain=False,
                    undeployed=1, unrecorded=0, idle={"a": dict(why="held: credit"), "z": dict(why="off")}, stuck=0, extra=[])
    assert got == ["STOP file present: nothing starts", "lanes off, by hand: b, c", "lane a idle: held: credit", "1 queued over 10 min with a free lane slot, oldest j (a, 20 min)",
                   "2 branches need an owner to land", "landing held on app by o (2 holds), 2 waiting: review first",
                   "2 finished jobs not landed after 6 h", "1 merges on main are not deployed (swarm deploy)"]


def _job(tmp, tid, lane, where=None, cwd=None, log=(), log_age=0.0, start_age=3600.0, live=True):
    (tmp / "taken").mkdir(exist_ok=True)
    head = f"lane: {lane}\n" + (f"where: {where}\n" if where else "") + (f"cwd: {cwd}\n" if cwd else "")
    (tmp / "taken" / f"{tid}.md").write_text(head + "\ntask\n")
    if log is not None:
        out = tmp / "out"; out.mkdir(exist_ok=True)
        p = out / f"{tid}.l.log"
        p.write_text("\n".join(log) + "\n")
        os.utime(p, (time.time() - log_age, time.time() - log_age))
    if live:
        (tmp / "live").mkdir(exist_ok=True)
        (tmp / "live" / f"{tid}.start").write_text(f"{time.time() - start_age}\n")


def test_running_rows_quiet_and_not_quiet(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    _job(tmp_path, "j-old", "laneA", log=["box-tokens in=1", "still working"], log_age=1200.0)
    _job(tmp_path, "j-fresh", "laneB", log=["fresh line"], log_age=60.0)
    cfg = {"lanes": {"laneA": {}, "laneB": {}}}
    rows = {r["id"]: r for r in top.running_jobs(tmp_path, cfg, cfg["lanes"], now)}
    assert rows["j-old"]["quiet"] is not None and rows["j-old"]["quiet"] >= 19 and rows["j-old"]["last"] == "still working"
    assert rows["j-fresh"]["quiet"] is None and rows["j-fresh"]["last"] == "fresh line"


def test_running_log_text_cannot_drive_the_terminal(tmp_path):
    now = dt.datetime.now(dt.timezone.utc)
    _job(tmp_path, "j-esc", "laneA", log=["\x1b]0;title\x07\x1b[31mred\x1b[0m\rtext", "\x1b[0m"])
    _job(tmp_path, "j-nolog", "laneA", log=None)
    rows = {r["id"]: r for r in top.running_jobs(tmp_path, {}, {}, now + dt.timedelta(hours=1))}
    assert rows["j-esc"]["last"] == "redtext"
    assert rows["j-nolog"]["quiet"] is None and rows["j-nolog"]["last"] == "-"


def test_running_box_record_stale_log_and_named_worktree(tmp_path, monkeypatch):
    now = dt.datetime.now(dt.timezone.utc)
    _job(tmp_path, "j-rec", "laneA", log=["early line"], log_age=1200.0)
    (tmp_path / "live" / "j-rec.box.json").write_text("{}")
    _job(tmp_path, "j-stale", "laneA", log=["last attempt"], log_age=7200.0, start_age=1200.0)
    _job(tmp_path, "j-tree", "laneA", log=["quiet log"], log_age=1200.0)
    brief = tmp_path / "taken" / "j-tree.md"
    brief.write_text("lane: laneA\nworktree: named\n\ntask\n")
    (tmp_path / "work" / "named").mkdir(parents=True)
    seen = []
    monkeypatch.setattr(top, "_activity_ts", lambda path: seen.append(path) or int(time.time()))
    rows = {r["id"]: r for r in top.running_jobs(tmp_path, {}, {}, now)}
    assert (rows["j-rec"]["quiet"], rows["j-rec"]["last"]) == (None, "(on a box)")
    assert (rows["j-stale"]["quiet"], rows["j-stale"]["last"]) == (None, "-")
    assert rows["j-tree"]["quiet"] is None and seen == [str(tmp_path / "work" / "named")]


def test_activity_works_without_the_cli_wiring(tmp_path, monkeypatch):
    monkeypatch.setattr(top._execute, "_run", None)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "f").write_text("x")
    assert top._activity_ts(str(tmp_path)) is not None


def test_running_silent_tool_and_box_job_are_not_flagged_quiet(tmp_path, monkeypatch):
    now = dt.datetime.now(dt.timezone.utc)
    _job(tmp_path, "j-silent", "laneS", log=["nothing"], log_age=1200.0)
    _job(tmp_path, "j-box", "laneB", where="sandbox", log=["box-tokens in=1 out=2"], log_age=1200.0)
    monkeypatch.setattr(top, "_tool_of", lambda lane: type("T", (), {"silent": bool((lane or {}).get("tool") == "devin")})())
    cfg = {"lanes": {"laneS": {"tool": "devin"}, "laneB": {}}}
    rows = {r["id"]: r for r in top.running_jobs(tmp_path, cfg, cfg["lanes"], now)}
    assert rows["j-silent"]["silent_tool"] is True and rows["j-silent"]["quiet"] is None
    assert rows["j-box"]["silent_tool"] is False and rows["j-box"]["quiet"] is None


def _fake_sleep(monkeypatch, draws):
    """End --watch after `draws` screens. top.time is the global module, so subprocess's own short sleeps pass through."""
    real, n = time.sleep, [0]
    def sleep(s):
        if s < 5: return real(s)
        n[0] += 1
        if n[0] >= draws: raise KeyboardInterrupt
    monkeypatch.setattr(top.time, "sleep", sleep)


def _watch_root(tmp_path, monkeypatch, capsys):
    for d in ("queue", "taken", "done", "live"):
        (tmp_path / d).mkdir()
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setitem(top.PULSE, "ROOT", tmp_path)
    monkeypatch.setattr(top, "service_state", lambda unit: "inactive")
    monkeypatch.setattr(cli._telemetry, "ROOT", tmp_path)
    cli._telemetry.connect().close()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    _fake_sleep(monkeypatch, 1)
    return tmp_path


def test_watch_height_cut_keeps_headline_and_stops(tmp_path, monkeypatch, capsys):
    _watch_root(tmp_path, monkeypatch, capsys)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fd=1, fallback=(100, 40): os.terminal_size((100, 20)))
    top.main(["--watch", "1"], extra_stops=lambda: ["stop one", "stop two", "stop three", "stop four", "stop five"])
    out = capsys.readouterr().out
    assert "SWARM" in out and "STOPS" in out and "stop five" in out
    import re as _re; assert _re.search(r"\+\d+ more lines", out)


def test_watch_bells_only_on_a_new_stop(tmp_path, monkeypatch, capsys):
    _watch_root(tmp_path, monkeypatch, capsys)
    draws = [["lane held until 12-28 09:09Z"], ["lane held until 12-28 09:09Z", "runner u is inactive: nothing starts"]]
    orig = top.collect
    state = {"i": 0}
    def fake(extra_stops=()):
        d = orig(extra_stops=())
        d["stops"] = draws[min(state["i"], len(draws) - 1)]; state["i"] += 1
        return d
    monkeypatch.setattr(top, "collect", fake)
    _fake_sleep(monkeypatch, 2)
    top.main(["--watch", "1"])
    out = capsys.readouterr().out
    assert out.count("\x07") == 1


def test_watch_no_bell_when_only_digits_change(tmp_path, monkeypatch, capsys):
    _watch_root(tmp_path, monkeypatch, capsys)
    draws = [["lane held until 12-28 09:09Z"], ["lane held until 12-29 10:10Z"]]
    orig = top.collect
    state = {"i": 0}
    def fake(extra_stops=()):
        d = orig(extra_stops=())
        d["stops"] = draws[min(state["i"], len(draws) - 1)]; state["i"] += 1
        return d
    monkeypatch.setattr(top, "collect", fake)
    _fake_sleep(monkeypatch, 2)
    top.main(["--watch", "1"])
    out = capsys.readouterr().out
    assert out.count("\x07") == 0


def test_lane_burn_out_needs_three_readings(tmp_path, monkeypatch):
    import sqlite3
    now = dt.datetime.now(dt.timezone.utc)
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE meter (lane TEXT, ts TEXT, window TEXT, used_frac REAL)")
    for i in range(2):
        con.execute("INSERT INTO meter VALUES ('laneW', ?, 'weekly window', ?)", (f"2026-12-2{i}T10:00Z", 10.0 + i))
    con.commit(); con.close()
    con = sqlite3.connect(db)
    rec = {"binding": ("weekly", 50.0), "windows": []}
    assert top._burn_out(tmp_path, {}, "laneW", now, rec, con) is None
    con.execute("INSERT INTO meter VALUES ('laneW', '2026-12-28T10:00Z', 'weekly window', 30.0)")
    con.commit()
    monkeypatch.setitem(top.PULSE, "telemetry", type("T", (), {"burn_block": lambda *a, **k: "2.00pt/job 3j left out 12-29 03:00Z pace 1.5%/h"})())
    assert top._burn_out(tmp_path, {}, "laneW", now, rec, con) == "12-29 03:00Z"
    con.close()


def test_meter_bar_reset_out_and_sparkline(tmp_path):
    now = dt.datetime.now(dt.timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    assert top._ts_label(now.timestamp() + 3600, now) == time.strftime("%H:%MZ", time.gmtime(now.timestamp() + 3600))
    assert top._ts_label(now.timestamp() + 40 * 86400, now) == time.strftime("%m-%d %H:%MZ", time.gmtime(now.timestamp() + 40 * 86400))
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (ended TEXT, landed INTEGER)")
    base = now - dt.timedelta(days=13)
    for i in range(14):
        con.execute("INSERT INTO jobs VALUES (?, 1)", ((base + dt.timedelta(days=i)).strftime("%Y-%m-%dT%H:%MZ"),))
    spark = top._sparkline(con, now)
    assert len(spark) == 14 and spark[-1] == "█"


def test_regressions_block_follows_stops_and_reads_stored_rows_only(tmp_path, monkeypatch):
    for d in ("queue", "taken", "done", "live"):
        (tmp_path / d).mkdir()
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setitem(top.PULSE, "ROOT", tmp_path)
    monkeypatch.setattr(top, "service_state", lambda unit: "active")
    monkeypatch.setattr(cli._telemetry, "ROOT", tmp_path)
    cli._telemetry.connect().close()
    from swarm.addons import regress
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    base = int(now // 3600) * 3600
    rows = [(base - h * 3600, "land6h_pct", 20.0 if (3 <= h <= 13 or h == 24) else 80.0) for h in range(1, 193)]
    regress.write_rows(tmp_path, rows)
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("top measured live"))
    monkeypatch.setattr(regress, "measure", boom)
    monkeypatch.setattr(regress, "work_gb", boom)
    d = top.collect(root=tmp_path)
    assert any("land6h_pct" in l for l in d["regressions"])
    titles = [l.split()[0] for l in top.render(d, width=100).splitlines() if l[:1].isupper()]
    assert titles[:3] == ["SWARM", "STOPS", "REGRESSIONS"]
    d["regressions"] = []
    titles = [l.split()[0] for l in top.render(d, width=100).splitlines() if l[:1].isupper()]
    assert "REGRESSIONS" not in titles


def test_top_host_reasons_give_the_job_id_query():
    d = dict(at="2026-12-29T00:00:00Z", running=0, total=1, queued=0, jobs_24h=0, stops=[], regressions=[],
             running_jobs=[], slots=dict(target=None, h1=None, h24=None),
             offload=dict(target=0, h1=None, h24=None, host_reasons=[["pinned where:host", 261]]),
             lanes={}, servers=dict(host=dict(load1=0, load5=0, cores=1, mem_free_mb=None, disk_used_pct=1), job_server=None,
                                    job_server_expected=False, boxes=dict(provider=None, busy=None, alive=None, month=None, budget=None, balance=None, jobs={})),
             landing=dict(ready=0, merged_today=0, resolving=0, needs_owner=0, in_6h=None, in_6h_prior=None, unmerged=None, holds=[]),
             backfill=dict(refill_on=False, refill_low=1, drafted=0, last_drafted_h=None, fill_result=None),
             queued_by_lane={}, evals=dict(now=dict(ok_pct=None, landed=0, fresh_tok_per_land=None),
                                           prior=dict(ok_pct=None, landed=0, fresh_tok_per_land=None), research=[], degraded={}))
    text = top.render(d, width=300)
    assert "ran here (24h): pinned where:host 261" in text
    assert "swarm sql" in text and "host_reason" in text and "where_run='host'" in text


def test_top_on_a_fresh_install_prints_an_empty_picture(tmp_path):
    """No telemetry db yet: top exits 0 with an empty picture instead of failing."""
    import shutil as _shutil
    root = tmp_path / "state"; root.mkdir()
    routing = tmp_path / "routing.json"
    _shutil.copy2(pathlib.Path(__file__).resolve().parents[1] / "examples/routing.example.json", routing)
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "SWARM_ROOT": str(root),
           "SWARM_ROUTING": str(routing), "SWARM_UV_RUN": "1"}
    r = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve().parents[1] / "swarm"), "top"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "SWARM " in r.stdout and "STOPS" in r.stdout and "no telemetry" not in r.stderr
    assert not (root / "telemetry.db").exists()
