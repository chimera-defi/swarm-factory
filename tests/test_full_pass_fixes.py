"""Defects the full read of 23 Dec found: keys in logs, job text read as a control signal, duties that starve or stop."""
import base64, json, os, shlex, sys, time
import pytest
from swarm import ops_loop as o
from swarm.core import config as routing
from swarm.app import runner
run = runner()
from swarm.core import campaign
from swarm.boxes import agent37 as sandbox_a37
from swarm.core import pools, privacy
from swarm.adapters import probe

KEY = "zz-fake-shared-key-0001"
RESET = "\x1b[0m"


def test_the_shared_key_is_never_in_a_box_command_and_scrub_knows_its_base64(monkeypatch):
    monkeypatch.setattr(run, "api_key", lambda *a: KEY)
    monkeypatch.setattr(run.pools, "api_key", lambda *a: KEY)
    monkeypatch.setattr(run, "R", {"lanes": {}})
    enc = base64.b64encode(KEY.encode()).decode()
    cmd = sandbox_a37.opencode_cmd("m/x", "Do it.")
    assert KEY not in cmd and enc not in cmd and f"rm -f {sandbox_a37.KEY_FILE}" in cmd
    assert run.scrub(f"echo {enc} | base64 -d; {KEY}") in ("echo *** | base64 -d; ***", "echo ***= | base64 -d; ***")


def test_every_opencode_job_gets_the_same_small_config(monkeypatch):
    monkeypatch.setattr(run, "pool_key", lambda L: KEY)
    monkeypatch.setattr(run.pools, "pool_key", lambda L: KEY)
    plain = {"model": "opencode/m"}
    lanes = {"plain": plain, "low": {**plain, "options": {"reasoningEffort": "low"}}, "keyed": {"model": "p/m", "key": "f", "base_url": "http://u"}}
    for name, L in lanes.items():
        env = pools.pool_env_attempt(L); config = env["OPENCODE_CONFIG_CONTENT"]; c = json.loads(config)
        assert c["tool_output"]["max_bytes"] == 16000 and c["permission"]["websearch"] == "allow", name
        assert ("OPENCODE_POOL_KEY" in env) == (name == "keyed") and KEY not in config
        assert shlex.quote(config) in sandbox_a37.opencode_cmd("m/x", "Do it.", config=config)   # a box runs with the host's config
    assert json.loads(pools.pool_env(lanes["low"])["OPENCODE_CONFIG_CONTENT"])["provider"]["opencode"]["models"]["m"] == {"options": {"reasoningEffort": "low"}}


def test_the_key_reaches_the_box_after_its_setup(monkeypatch, tmp_path):
    import subprocess
    from swarm.boxes import job as sandbox
    subprocess.run("git init -q -b main . && echo a > a && git add a && git -c user.email=a@b -c user.name=a commit -qm a", shell=True, cwd=tmp_path, check=True)
    seen = []
    class Box:
        BOOTS, drs = {}, staticmethod(lambda did, cmd, *a, **k: (seen.append(cmd), (0, "ok|/bin/uv||" if "S=no" in cmd else "0|"))[1])
        put, get = staticmethod(lambda *a: True), staticmethod(lambda *a: b"")
    try: sandbox.run_job("d", "t", str(tmp_path), "THE-RUN", "", 5, backend=Box, before_run=lambda: seen.append("KEY"))
    except Exception: pass   # the stub answers only the setup
    at = seen.index("KEY")
    assert any("S=no" in c for c in seen[:at]) and "THE-RUN" in seen[at + 1]


def test_a_key_written_as_prose_marks_a_brief():
    hit = lambda s: any(n == "key-assign" for _, n in privacy.privacy_scan(s))
    assert all(map(hit, ("secret key: abcd1234abcd1234", "password for db: abcd1234abcd1234", "api_key (prod): abcd1234abcd1234")))
    assert not any(map(hit, ("the password field: see docs/page12/reference34", "api_key: routing.save_key1234()", "secret name: SERVICE_KEY_2024_PROD")))


def test_a_verdict_stands_unless_the_last_message_says_the_commit_could_not_be_read():
    recovered = f"fatal: ambiguous argument 'main'{RESET}\nAll read.\nVERDICT: land, no defects\n"
    blind = f"ls{RESET}\nThe diff could not be read.\nVERDICT: drop, nothing to review\n"
    assert not run.review_unreadable(recovered) and run.review_unreadable(blind)
    assert run.review_unreadable("fatal: bad revision 'abc'\nno answer")
    bundle = f"x{RESET}\nVERDICT 1: land, fine\nVERDICT 2: drop, the diff could not be read\n"
    assert not run.review_unreadable(bundle, batched=True)


def test_unreadable_diff_means_the_diff_itself_was_not_read():
    readable = (
        "diff text only and could not read the file",
        "diff (no checkout was reachable from this session, so I could not run",
        "diff as pasted. I ran no tests and could not read",
    )
    assert not any(map(run.review_unreadable, readable))
    assert run.review_unreadable("I could not read the diff")


def test_a_newer_reading_beats_an_older_operator_one(tmp_path):
    now = time.time()
    day = time.strftime("%a", time.gmtime(now + 3 * 86400)).lower()   # a reset days away, so the 2 h old reading is never behind it
    R = {"lanes": {"x": {"model": "a/b", "gateway": "gx", "windows": [{"kind": "weekly", "resets": f"fixed {day} 00:00Z"}]}}}
    probe.write_operator_meter(tmp_path, R, "x", "reset", now - 7200)
    read = lambda: {w["kind"]: w["pct"] for w in probe.quota_readings(tmp_path, R, now)["x"]["windows"]}
    assert read()["weekly"] == 0
    probe._QUOTA_CACHE.clear()
    (tmp_path / "POOL_USAGE.tsv").write_text(f"{int(now - 60)} gx ok weekly=0.40\n")
    assert read()["weekly"] == 40


def test_a_campaign_below_the_privacy_line_is_read():
    assert campaign.header("cwd: /x\nlane: any\nprivacy: private\ncampaign: 834\nDo it.")["campaign"] == "834"


def test_routing_falls_back_to_a_valid_backup_only_for_readers(tmp_path, monkeypatch, capsys):
    live = tmp_path / "routing.json"; good = json.load(open(routing.PATH))
    (tmp_path / "routing.bak-1").write_text(json.dumps(good)); live.write_text("{broken")
    monkeypatch.setattr(routing, "PATH", live)
    with pytest.raises((SystemExit, ValueError)): routing.load(live, strict=True)
    assert routing.load(live)["lanes"].keys() == good["lanes"].keys() and "bak-1" in capsys.readouterr().err


def test_the_money_stop_is_never_quarantined(monkeypatch, tmp_path):
    monkeypatch.setattr(o, "ROOT", tmp_path)
    assert "paid_guard" in o.NEVER_QUARANTINE


def test_a_lane_is_degraded_by_fresh_failures_only(tmp_path, monkeypatch):
    import datetime as dt
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path); monkeypatch.setattr(T, "DB", tmp_path / "telemetry.db", raising=False)
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc); at = lambda m: T.iso(now - dt.timedelta(minutes=m)); con = T.connect()
    fail = lambda job, m: con.execute("INSERT INTO failures (ts, lane, job, cause, blame) VALUES (?,?,?,?,?)", (at(m), "x", job, "rate_limit_429", "provider"))
    fail("a", 24 * 60); fail("b", 24 * 60 - 5); assert T.degraded(con, "x", now) == ""
    fail("c", 30); fail("d", 20); assert T.degraded(con, "x", now) == "2 consecutive provider failures"
    con.execute("INSERT INTO jobs (id, job, lane, brief_type, kind, ended, ok, success) VALUES ('s','s','x','build','work',?,1,1)", (at(10),))
    assert T.degraded(con, "x", now) == ""; con.close()


def test_a_lane_is_degraded_by_jobs_that_end_ok_without_success(tmp_path, monkeypatch):
    import datetime as dt
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    con = T.connect()
    for i in range(11):
        hours, ok = (0, 0) if i < 5 else (5, 1)
        con.execute("INSERT INTO jobs (id, job, lane, brief_type, kind, ended, ok, success) VALUES (?,?,'x','build','work',?,1,?)",
                    (str(i), str(i), T.iso(now - dt.timedelta(hours=hours, minutes=5)), ok))
    assert T.degraded(con, "x", now) == "1h success 0% vs 24h 55%"
    con.close()


def test_a_custom_provider_lane_passes_its_effort_variant_as_reasoning_effort(monkeypatch):
    monkeypatch.setattr(run, "pool_key", lambda L: KEY)
    monkeypatch.setattr(run.pools, "pool_key", lambda L: KEY)
    mod = "PrimeIntellect/INTELLECT-4-free"
    L = {"model": "prime/" + mod, "gateway": "prime", "key": "k", "base_url": "https://api.pinference.ai/api/v1", "variant": "low"}
    cfg = lambda x: json.loads(pools.pool_env_attempt(x)["OPENCODE_CONFIG_CONTENT"])["provider"]["prime"]["models"]
    assert cfg(L)[mod] == {"options": {"reasoningEffort": "low"}}
    assert cfg({**L, "options": {"reasoningEffort": "high"}})[mod] == {"options": {"reasoningEffort": "high"}}
    assert cfg({**L, "native": True})[mod] == {}   # native providers take effort, not reasoningEffort
    assert cfg({**L, "variant": "unsafe"})[mod] == {}
