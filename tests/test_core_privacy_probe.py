"""core.privacy and adapters.probe: the privacy markers/redaction and the quota/meter readings moved out of routing.py.
Each module is exercised through its own public surface; the injected callbacks are wired by the test, exactly as
routing wires them, so neither module needs a flat root import."""
import calendar
import contextlib
import io
import json
import os
import pathlib
import sys
import time
import urllib.error

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import privacy as P          # noqa: E402
from swarm.core import quota as Q            # noqa: E402
from swarm.core import secrets as S          # noqa: E402
from swarm.core import settings               # noqa: E402
from swarm.adapters import probe as PR       # noqa: E402


def _iso(t):
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))


# ---------------------------------------------------------------- privacy

def test_privacy_configure_wires_the_config_loader_and_path(tmp_path):
    cfg = {"repos": {"private": ["privrepo", "/srv/extrapriv/"], "extra_private": ["~/work/secret-repo"]}}
    rp = tmp_path / "routing.json"
    rp.write_text("{}")
    P.configure(load=lambda: cfg, path=lambda: rp)
    assert P.private_repo_names() == {"privrepo", "extrapriv", "secret-repo"}
    rx = P.private_repo_marker()
    assert rx is not None and rx.search("workspace/privrepo/x.py")
    assert rx.search("privrepo-notes/README.md") is None   # a longer word that merely starts with the name is not private


def test_privacy_scan_flags_markers_and_private_repos_without_values():
    conf = {"repos": {"private": ["privrepo"]}}
    hits = P.privacy_scan("cwd: /tmp\nlane: any\nmail bob@example.com\nsee privrepo/x.py\n", conf)
    assert (3, "email") in hits and (4, "private-repo") in hits
    assert all(isinstance(ln, int) and isinstance(name, str) for ln, name in hits)


def test_the_configs_own_markers_mark_a_brief_private(monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "privacy.markers", ({"ledger-row": r"\|\s*\d{1,4}\s*\|\s*\d{2}-\d{2}\b"}, ""))
    brief = "cwd: /tmp\nlane: any\nRow: | 889 | 12-24 23:46Z | Operator: keep history |\n"
    assert P.privacy_scan(brief, {}) == [(3, "ledger-row")]
    assert "privacy: private" in P.mark_private(brief)
    assert P.privacy_scan("| lane | jobs |\n| 3 | 12 |\n", {}) == []


def test_private_repo_paths_resolve_under_workspace_and_absolute():
    cfg = {"repos": {"workspace": "/w/", "private": ["privrepo"], "extra_private": ["~/srv/secret-repo", "/abs/other"]}}
    assert P.private_repo_paths(cfg) == {"/w/privrepo", os.path.expanduser("~/srv/secret-repo"), "/abs/other"}


def test_privacy_unsafe_and_redact_only_touch_literal_keys():
    conf = {"privacy": {"redact": ["key-token"]}}
    unsafe = P.privacy_unsafe("api_key = sk-live-abcdefgh12345678\n")
    assert (1, "key-assign") in unsafe and (1, "key-token") in unsafe and all(n in P.PRIVACY_UNSAFE for _, n in unsafe)
    out = P.redact("use sk-live-abcdefgh12345678 now\n", conf)
    assert "sk-live-abcdefgh12345678" not in out and "[redacted:key-token]" in out
    # a marker that is not in the redact set is left alone (marked private, never redacted)
    assert P.redact("mail bob@example.com now\n", conf) == "mail bob@example.com now\n"
    assert P.redact(None) == "" and P.redact("") == ""


def test_privacy_redact_markers_default_and_empty():
    assert P.privacy_redact_markers() == P.PRIVACY_UNSAFE
    assert P.privacy_redact_markers({"privacy": {"redact": []}}) == set()
    assert P.privacy_redact_markers({"privacy": {"redact": ["jwt", 7]}}) == {"jwt"}


def test_public_only_line_and_mark_private():
    assert P.public_only_line(True) == P.PUBLIC_ONLY_LINE
    assert P.public_only_line(False) == ""
    marked = P.mark_private("cwd: /tmp\nlane: any\nDo it.\n")
    assert "privacy: private" in marked
    assert P.mark_private(marked) == marked   # idempotent
    assert P.mark_private("not a brief\n") == "not a brief\n"


def test_secret_value_delegates_to_core_secrets():
    assert P.secret_value("sk-raw-token==") == S.file_value("sk-raw-token==")
    assert P.secret_value("NAME=value") == "value"


# ---------------------------------------------------------------- probe

def _configure_probe(cfg):
    PR.configure(quota=Q, load=lambda: cfg, lane_held=lambda *a, **k: False, providers=None, db="telemetry.db")


def test_probe_meter_state_round_trip(tmp_path):
    _configure_probe({})
    assert PR.read_meter_state(tmp_path) == {}
    PR.write_meter_state(tmp_path, {"x": {"source": "operator", "used_pct": 10.0}})
    assert PR.read_meter_state(tmp_path)["x"]["used_pct"] == 10.0
    PR.save_lane_reading(tmp_path, "y", {"source": "reset", "used_pct": 0.0})
    assert set(PR.read_meter_state(tmp_path)) == {"x", "y"}


def test_probe_parse_pct_and_lane_aliases():
    assert PR._parse_pct("40%") == 40.0 and PR._parse_pct(0.4) == 0.4
    assert PR._parse_pct("x") is None and PR._parse_pct("") is None
    cfg = {"lanes": {"commandcode": {"gateway": "cc"}, "godeepseek": {"gateway": "go"}}}
    alias = PR._lane_aliases(cfg)
    assert alias["cc"] == "commandcode" and alias["command code"] == "commandcode" and alias["go"] == "godeepseek"
    cfg["lanes"]["sibling"] = {"gateway": "commandcode", "model": "godeepseek/other"}
    alias = PR._lane_aliases(cfg)
    assert alias["commandcode"] == "commandcode" and alias["godeepseek"] == "godeepseek"


def test_probe_lane_quota_reads_meters_md(tmp_path):
    cfg = {"lanes": {"commandcode": {"model": "commandcode/m", "gateway": "cc", "reset": "daily", "budget_jobs": 100}}}
    _configure_probe(cfg)
    now = time.time()
    (tmp_path / "METERS.md").write_text(f"commandcode 5h=40% at={_iso(now)}\n")
    q = PR.lane_quota(cfg, "commandcode", tmp_path, now)
    assert abs(q["used_pct"] - 40.0) < 0.01 and q["binding"] == ("5h", 40.0)


def test_probe_quota_pulse_shows_real_reading_or_no_reading(tmp_path):
    cfg = {"lanes": {"commandcode": {"model": "commandcode/m", "gateway": "cc", "reset": "daily", "budget_jobs": 100},
                     "devin": {"model": "devin/m", "gateway": "devin", "reset": "daily", "budget_jobs": 10}}}
    _configure_probe(cfg)
    now = time.time()
    (tmp_path / "METERS.md").write_text(f"commandcode 5h=40% at={_iso(now)}\n")
    real = PR.lane_quota(cfg, "commandcode", tmp_path, now)
    missing = PR.lane_quota(cfg, "devin", tmp_path, now)
    assert missing["used_pct"] is None and missing["used"] is None
    assert PR.quota_window_cell(missing) == "no reading"
    assert "5h 40%" in PR.quota_window_cell(real)
    lines = PR.quota_pulse_lines(cfg, tmp_path, now)
    assert any("commandcode" in l and "5h 40%" in l for l in lines)
    assert any(l.startswith("devin") and "no reading" in l for l in lines)


def test_probe_quota_pulse_names_cap0_lanes_from_pool_tune(tmp_path):
    cfg = {"lanes": {"omp": {"model": "omp/m", "gateway": "omp", "reset": "daily", "budget_jobs": 100, "cap": 0, "plan_usd": 120},
                     "fw": {"model": "fw/m", "gateway": "fw", "reset": "daily", "budget_jobs": 10, "cap": 0},
                     "quiet": {"model": "q/m", "gateway": "q", "reset": "daily", "budget_jobs": 10, "cap": 0, "plan_usd": 50},
                     "bnd": {"model": "b/m", "gateway": "b", "reset": "daily", "budget_jobs": 10, "cap": 5, "plan_usd": 9},
                     "run": {"model": "r/m", "gateway": "r", "reset": "daily", "budget_jobs": 10, "cap": 3, "plan_usd": 7}}}
    cfg["bounds"] = {"bnd": [0, 0]}
    _configure_probe(cfg)
    now = time.time()
    def iso(t): return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    (tmp_path / "POOL_TUNE.tsv").write_text(
        "ts\tlane\told\tnew\treason\n"
        f"{iso(now - 6 * 86400)}\tfw\t3\t0\tcap cut\n"
        f"{iso(now - 2 * 86400)}\tfw\t0\t2\tback\n"
        f"{iso(now - 3600)}\tomp\t8\t0\tquota spent\n")
    lines = PR.quota_pulse_lines(cfg, tmp_path, now)
    assert "PLAN OFF: omp 0d (quota spent)" in lines
    assert "PLAN OFF: quiet since ?" in lines
    assert "PLAN OFF: bnd since ?" in lines
    assert "off: fw 6d" in lines
    assert not any(l.startswith("PLAN OFF: run") for l in lines)


def test_probe_quota_readings_skips_report_when_no_providers(tmp_path):
    cfg = {"lanes": {"omp": {"model": "omp/m", "gateway": "omp", "reset": "rolling:18000", "budget_jobs": 100}}}
    _configure_probe(cfg)
    now = time.time()
    (tmp_path / "METERS.md").write_text(f"omp 5h=4% weekly=90% at={_iso(now)}\n")
    reads = PR.quota_readings(tmp_path, cfg, now)
    assert {w["kind"]: w["pct"] for w in reads["omp"]["windows"]} == {"5h": 4.0, "weekly": 90.0}


def test_an_empty_or_impossible_quota_window_is_no_reading_not_zero_percent():
    now = time.time()
    vals, _resets, _extra, _stopped = PR._probe_reply("commandcode", {"windowLimits": {"fiveHour": {}, "weekly": {"used": 12, "cap": 100}}}, now)
    assert "5h" not in vals and vals["weekly"] == 12
    vals, _resets, _extra, _stopped = PR._probe_reply("vercel", {"token_pass": {"remaining": -5, "granted": -1}}, now)
    assert "monthly" not in vals


def test_probe_boost_line_and_no_api_lanes(tmp_path):
    _configure_probe({})
    assert PR.boost_line({"boost": {"model": "m", "until": time.time() + 3600}}).startswith("Ultra Fast until ")
    assert PR.boost_line({"boost": {"model": "m", "until": time.time() - 1}}) is None
    assert PR.boost_line({}) is None
    lanes = PR.no_api_lanes(tmp_path, {"lanes": {"mine": {"gateway": "devin"}, "x": {"gateway": "y"}}})   # no NO_API.md: by provider
    assert [lane for lane, _url, _note in lanes] == ["mine"]


def test_probe_boost_line_shows_date_only_when_not_today():
    _configure_probe({})
    now = calendar.timegm((2026, 12, 26, 12, 0, 0))
    assert PR.boost_line({"boost": {"model": "m", "until": "2026-12-27T00:00:00Z"}}, now) == "Ultra Fast until 12-27 00:00Z"
    assert PR.boost_line({"boost": {"model": "m", "until": "2026-12-26T18:30:00Z"}}, now) == "Ultra Fast until 18:30Z"
    assert PR.boost_line({"boost": {"model": "m", "until": now + 3600}}, now).endswith("13:00Z")


def test_probe_due_browser_meter_uses_pool_usage(tmp_path):
    now = time.time()
    cfg = {"lanes": {"fw": {"model": "fireworks/auto", "gateway": "fireworks", "meter": "browser",
                            "boost": {"model": "ultra", "until": now + 3600}}}}
    _configure_probe(cfg)
    assert PR.due("fw", tmp_path, cfg, now)[0] is True   # no row
    (tmp_path / "POOL_USAGE.tsv").write_text(f"{int(now - 3600)}\tfireworks\t0\tmonthly=0.10 session=0.05\n")
    assert PR.due("fw", tmp_path, cfg, now)[0] is False  # fresh under Ultra Fast
    (tmp_path / "POOL_USAGE.tsv").write_text(f"{int(now - 8 * 3600)}\tfireworks\t0\tmonthly=0.10 session=0.05\n")
    assert PR.due("fw", tmp_path, cfg, now)[0] is True   # stale row


def test_probe_due_far_reset_does_not_freeze_a_reading(tmp_path):
    now = time.time()
    _configure_probe({})
    PR.configure(quota=Q)
    far = Q.iso_ts(now + 5 * 86400)
    (tmp_path / "METERS.md").write_text(f"omp weekly=100 reset_weekly={far} at={_iso(now - 3600)}\n")
    assert PR.probe_due(tmp_path, "omp", {}, now) is False
    (tmp_path / "METERS.md").write_text(f"omp weekly=100 reset_weekly={far} at={_iso(now - 6 * 3600)}\n")
    assert PR.probe_due(tmp_path, "omp", {}, now) is True


def test_probe_offpeak_backlog_uses_injected_lane_held(tmp_path):
    cfg = {"lanes": {"pa": {"gateway": "gA", "backlog_offpeak": True,
                            "windows": [{"days": "all", "utc": "00:00-06:00", "price_mult": 0.5}]},
                     "pb": {"gateway": "gB", "backlog_offpeak": True,
                            "windows": [{"days": "all", "utc": "00:00-06:00", "price_mult": 0.5}]}}}
    PR.configure(quota=Q, load=lambda: cfg, lane_held=lambda holds, lane, L, now: lane == "pb", providers=None)
    tue_2 = calendar.timegm((2026, 12, 22, 2, 0, 0))   # Tuesday 02:00Z, inside the cheap window
    assert PR.offpeak_backlog(cfg, {}, tue_2) == ["pa"]        # pb is held, pa is not
    assert PR.offpeak_backlog(cfg, {}, calendar.timegm((2026, 12, 22, 9, 0, 0))) == []   # peak: no top-up


def test_fw_meter_prompt_requires_the_ultrafast_fields_and_source():
    line = PR.FW_PROMPT[PR.FW_PROMPT.index("answer with ONE line of JSON only:"):]
    for key in ("ultrafast_active", "ultrafast_end", "ultrafastModel", "ultrafast_source"):
        assert f'"{key}"' in line, key


def test_apply_ultrafast_boosts_only_a_free_source(tmp_path, monkeypatch):
    from conftest import lane, write_routing
    _configure_probe({})
    rp = write_routing(tmp_path / "routing.json", {"fireworks": lane(model="fireworks/auto", gateway="fireworks")})
    monkeypatch.setenv("SWARM_ROUTING", str(rp))
    now = calendar.timegm((2026, 12, 22, 6, 0, 0)); end = "2026-12-23T00:00:00Z"
    base = {"monthly": 10, "session": 5, "ultrafast_active": True, "ultrafast_end": end,
            "ultrafastModel": "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"}
    for d in ({**base, "ultrafast_source": "paid"}, {**base, "ultrafast_source": "unknown"}, base):
        assert PR.apply_ultrafast("fireworks", d, now) is None
        assert "boost" not in json.loads(rp.read_text())["lanes"]["fireworks"]
    assert PR.apply_ultrafast("fireworks", {**base, "ultrafast_source": "free"}, now) == end
    assert json.loads(rp.read_text())["lanes"]["fireworks"]["boost"] == {"model": base["ultrafastModel"], "until": end, "cap": 1}


def test_apply_ultrafast_respects_auto_boost_false(tmp_path, monkeypatch):
    from conftest import lane, write_routing
    _configure_probe({})
    rp = write_routing(tmp_path / "routing.json", {"fireworks": lane(model="fireworks/auto", gateway="fireworks", auto_boost=False)})
    monkeypatch.setenv("SWARM_ROUTING", str(rp))
    now = calendar.timegm((2026, 12, 22, 6, 0, 0)); end = "2026-12-23T00:00:00Z"
    d = {"monthly": 10, "session": 5, "ultrafast_active": True, "ultrafast_end": end, "ultrafast_source": "free",
         "ultrafastModel": "accounts/fireworks/routers/deepseek-v4p1-flash-1214-ultrafast"}
    assert PR.apply_ultrafast("fireworks", d, now) is None
    assert "boost" not in json.loads(rp.read_text())["lanes"]["fireworks"]


def test_fw_meter_parse_handle_and_main(tmp_path):
    from swarm.adapters import probe
    assert probe.parse_reply('blah {"monthly":43.53,"session":21.66,"monthly_reset_ms":1,"session_reset_ms":2}')["monthly"] == 43.53
    assert probe.parse_reply('{"monthly":"41.7%","session":"0%"}')["monthly"] == 41.7
    assert probe.parse_reply('{"monthly":41.7,"session":null}')["session"] == 0
    bad = probe.parse_reply('{"monthly":-1,"session":"oops"}')
    assert bad["error"] == "bad numbers: monthly=-1 session='oops'", bad
    assert "error" in probe.parse_reply('{"monthly":50,"session":NaN}')
    assert "error" in probe.parse_reply('{"monthly":50,"session":-1}')
    assert "error" in probe.parse_reply('{"session":50}')
    rc = probe.handle_reply('done {"monthly":43.53,"session":21.66,"monthly_reset_ms":1,"session_reset_ms":2}', root=tmp_path, now=1700000000)
    assert rc == 0, rc
    rows = (tmp_path / "POOL_USAGE.tsv").read_text().splitlines()
    assert rows == ["1700000000\tfireworks\t0\tmonthly=0.4353 session=0.2166"], rows
    rc2 = probe.handle_reply('{"error":"login required"}', root=tmp_path, now=1700000060)
    assert rc2 == 1, rc2
    assert (tmp_path / "POOL_USAGE.tsv").read_text().splitlines() == rows, "error reply must append nothing"
    assert probe.parse_reply('{"error":"login required"}') == {"error": "signed out"}
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc4 = probe.handle_reply("no planUsage: every connected browser is signed out", root=tmp_path, now=1700000090)
    assert rc4 == 1 and buf.getvalue().strip() == "fw_meter: signed out", (rc4, buf.getvalue())
    assert (tmp_path / "POOL_USAGE.tsv").read_text().splitlines() == rows
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        rc5 = probe.handle_reply("no json here", root=tmp_path, now=1700000120)
    assert rc5 == 0 and buf2.getvalue() == "fw_meter skip: no json\n", (rc5, buf2.getvalue())
    assert (tmp_path / "POOL_USAGE.tsv").read_text().splitlines() == rows, "no-json skip must append nothing"
    (tmp_path / "POOL_USAGE.tsv").write_text(f"{int(1700000120 - 25 * 3600)}\tfireworks\t0\tmonthly=0.4353 session=0.2166\n")
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        rc6 = probe.handle_reply("no json here", root=tmp_path, now=1700000120)
    assert rc6 == 1 and "fw_meter:" in buf3.getvalue() and "no json" in buf3.getvalue(), (rc6, buf3.getvalue())
    assert (tmp_path / "POOL_USAGE.tsv").read_text().splitlines()[-1].split("\t")[0] == str(int(1700000120 - 25 * 3600))

    class R:
        stdout = '{"monthly":10,"session":5,"monthly_reset_ms":1,"session_reset_ms":2}'

    launched = []
    argv, run = ["--root", str(tmp_path)], lambda: launched.append(1) or R()
    _configure_probe({"lanes": {"fireworks": {"gateway": "fireworks"}}})
    assert probe.fw_meter(argv, run) == 1 and not launched, "no browser starts for a lane that did not ask for it"
    _configure_probe({"lanes": {"mine": {"gateway": "fireworks", "meter": "browser"}}})
    assert probe.fw_meter(argv, run) == 0 and launched
    assert len((tmp_path / "POOL_USAGE.tsv").read_text().splitlines()) == 2 and "mine monthly=10" in (tmp_path / "METERS.md").read_text()


def test_fw_meter_skips_when_no_browser_is_connected(tmp_path):
    for err in ("Chrome extension not connected: list_connected_browsers returned no browsers",
                "no Chrome browser connected: nothing to drive",
                "no connected browsers", "no browsers are connected"):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = PR.handle_reply(json.dumps({"error": err}), root=tmp_path)
        assert rc == 0 and buf.getvalue() == f"fw_meter skip: {err}\n", (rc, buf.getvalue())
    for reply in ('{"error":"login required"}', '{"error":"parse failed: no planUsage"}', "no json here"):
        assert PR.handle_reply(reply, root=tmp_path) == 1, reply
    assert not (tmp_path / "POOL_USAGE.tsv").exists()


def test_redact_removes_a_whole_pem_block_even_when_truncated():
    begin = "-----%s RSA PRIVATE KEY-----" % "BEGIN"
    end = "-----%s RSA PRIVATE KEY-----" % "END"
    for text in (f"{begin}\nYWJjZGVm\n{end}\n", f"{begin}\nYWJjZGVm\n"):
        assert "YWJjZGVm" not in P.redact(text)


def _probe_lanes(tmp_path, **lanes):
    """{lane: gateway} with a key of its own each, under names the code does not know."""
    for n in lanes: (tmp_path / f"{n}.key").write_text(f"key-{n}\n")
    return {"lanes": {n: {"key": str(tmp_path / f"{n}.key"), "gateway": gw} for n, gw in lanes.items()}}


def test_a_provider_that_refuses_is_not_asked_again_and_the_others_are_still_read(tmp_path):
    cfg, calls = _probe_lanes(tmp_path, a1="prime", a2="prime", b="vercel"), []

    def opener(req, timeout=None):
        calls.append(req.host)
        if "prime" in req.host: raise urllib.error.HTTPError(req.full_url, 429, "slow down", {}, io.BytesIO(b""))
        return {"token_pass": {"remaining": "2", "granted": "4", "window": None}}

    out = PR.probe_all(tmp_path, cfg, opener=opener, sleep=lambda s: None)
    assert len(calls) == 2 and "a1:stopped, a2:stopped, b;" in out and "stopped on HTTP 429" in out
    assert "b monthly=50" in (tmp_path / "METERS.md").read_text()


def test_two_accounts_of_one_provider_are_read_with_their_own_keys(tmp_path):
    cfg = _probe_lanes(tmp_path, a1="prime", a2="prime")
    PR.probe_all(tmp_path, cfg, opener=lambda req, timeout=None: {"balance_usd": 7 if req.headers["Authorization"].endswith("a1") else 99}, sleep=lambda s: None)
    text = (tmp_path / "METERS.md").read_text()
    assert "balance=7.00USD" in text and "balance=99.00USD" in text


def test_operator_meter_records_reading_and_reset_clears_devin_block(tmp_path):
    cfg = {"lanes": {"devin": {"tool": "devin", "model": "devin/m", "gateway": "devin", "reset": "daily", "budget_jobs": 10}}}
    _configure_probe(cfg)
    (tmp_path / "devin_quota.json").write_text('{"at": 1700000000}')
    out_set = PR.operator_meter(tmp_path, cfg, "devin", "used=42")
    assert "daily=42" in out_set and "42" in (tmp_path / "METERS.md").read_text()
    out_rst = PR.operator_meter(tmp_path, cfg, "devin", "reset")
    assert "block cleared" in out_rst and not (tmp_path / "devin_quota.json").exists()


def _guarded(monkeypatch, tmp_path, usage):
    (tmp_path / "k").write_text("test-key\n")
    data = {"lanes": {"mine": {"gateway": "flyrouter", "cap": 5, "key": str(tmp_path / "k")}, "other": {"gateway": "x", "cap": 2}},
            "site": {"notify_cmd": ["pager", "{text}"]}}
    _configure_probe(data); sent = []
    monkeypatch.setattr(PR, "_flyrouter_get", lambda path, key: {"total_usage": usage})
    monkeypatch.setattr(PR._config, "save_routing", lambda mut, path=None: mut(data))
    monkeypatch.setattr(PR._config, "_parsed", lambda *a, **k: data)
    monkeypatch.setattr(PR.subprocess, "run", lambda a, **k: sent.append(a))
    return data, sent


def test_flyrouter_guard_caps_the_lane_and_pages_on_any_charge(monkeypatch, tmp_path):
    data, sent = _guarded(monkeypatch, tmp_path, 3.5)
    assert PR.flyrouter_guard() == 1
    assert data["lanes"]["mine"]["cap"] == 0 and data["bounds"] == {"mine": [0, 0]} and data["lanes"]["other"]["cap"] == 2
    assert sent[0][0] == "pager" and "FlyRouter charged" in sent[0][1]


def test_flyrouter_guard_does_nothing_without_a_charge_or_a_lane(monkeypatch, tmp_path, capsys):
    data, sent = _guarded(monkeypatch, tmp_path, 0)
    assert PR.flyrouter_guard() == 0 and data["lanes"]["mine"]["cap"] == 5 and not sent
    _configure_probe({})
    assert PR.flyrouter_guard() == 1 and capsys.readouterr().out.count("\n") == 1, "one line, no traceback"


def test_fw_chrome_read_refreshes_the_meters_line_over_a_stale_suspend_line(tmp_path):
    (tmp_path / "METERS.md").write_text(
        "# h\nfireworks monthly=0 account=acct-example suspend=CREDIT_DEPLETED at=2026-12-23 13:07Z\n")
    PR.refresh_fw_meters(tmp_path, {"monthly": 4.0, "session": 21.0,
                                    "monthly_reset_ms": 1800489600000.0, "session_reset_ms": 1798251540000.0},
                         now=1700000000)
    text = (tmp_path / "METERS.md").read_text()
    assert "suspend=CREDIT_DEPLETED" not in text and "account=" not in text
    m = Q.meter_line([l for l in text.splitlines() if l.startswith("fireworks ")][0], 1700000000)
    assert m["used"].get("monthly") == 4.0 and m["used"].get("daily") == 21.0
    assert m["dated"] and m["resets"].get("monthly")


def test_vercel_probe_skips_a_null_window_and_carries_granted_remaining():
    now = 1700000000
    plus = {"balance": "2.74", "token_pass": {"granted": "18.06", "remaining": "12.55",
                                              "resets_at": "2027-01-20T08:00:00.000Z", "window": None},
            "total_used": "13.08"}
    vals, resets, extra, held = PR._probe_reply("vercel", plus, now)
    assert "5h" not in vals and abs(vals["monthly"] - (100 - 100 * 12.55 / 18.06)) < 1e-6
    assert extra.get("granted") == "18.06" and extra.get("remaining") == "12.55"
    old = {"token_pass": {"window": {"limit": "4", "used": "1", "resets_at": "2026-12-01T00:00:00.000Z"},
                          "remaining": "2", "granted": "4", "resets_at": "2026-12-01T00:00:00.000Z"}}
    vals2, _, _, _ = PR._probe_reply("vercel", old, now)
    assert vals2.get("5h") == 25.0


def test_probe_profiles_and_aliases_come_from_config(tmp_path):
    now = time.time()
    key = tmp_path / "key"; key.write_text("secret-key\n")
    cfg = {"quota": {
        "probes": {"acme": ("https://acme.invalid/v1/usage", (("5h", "usage.rolling", "percent", None, "resetsAt", 1, 0),), "plan")},
        "lane_aliases": {"acme cloud": "acme"},
    }, "lanes": {"mine": {"model": "acme/m", "gateway": "acme", "key": str(key), "reset": "daily", "budget_jobs": 100}}}
    _configure_probe(cfg)
    assert PR._lane_aliases(cfg)["acme cloud"] == "mine"
    assert PR.probe_name({"gateway": "acme"}, cfg) == "acme" and PR.probe_name({"gateway": "acme"}, {}) == ""
    assert PR.probe_name({"gateway": "vercel"}, {}) == "vercel"
    seen = []
    def opener(req, timeout=0):
        seen.append((req.full_url, req.headers.get("Authorization")))
        return {"usage": {"rolling": {"percent": 40, "resetsAt": now + 3600}}, "plan": {"name": "pro"}}
    assert PR.probe_all(root=tmp_path, cfg=cfg, now=now, opener=opener, sleep=lambda s: None) == "mine"
    assert seen == [("https://acme.invalid/v1/usage", "Bearer secret-key")]
    text = (tmp_path / "METERS.md").read_text()
    assert text.startswith("mine 5h=40 ")


def test_privacy_unsafe_skips_the_path_markers_that_stall_on_long_lines(monkeypatch):
    class Stall:
        def finditer(self, line): raise AssertionError("a non-key marker ran")
    monkeypatch.setattr(P, "PRIVACY_MARKERS", (("secret-path", Stall()), *(m for m in P.PRIVACY_MARKERS if m[0] in P.PRIVACY_UNSAFE)))
    assert P.privacy_unsafe("a" * 1000 + "\napi_key = " + "sk-" + "a1" * 10) == [(2, "key-token"), (2, "key-assign")]


def test_secret_path_marker():
    marks = P.markers()
    rx = next((r for n, r in marks if n == "secret-path"), None)
    assert rx is not None, "secret-path marker should exist"
    assert rx.search("/home/user/.config/swarm/secrets")
    assert rx.search("/Users/you/.config/swarm/secrets")
    assert rx.search("/home/user/priv_reports")
    assert not rx.search("just some normal text")
