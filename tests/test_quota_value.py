"""Scheduled quota reads append history and the provider value table divides meter change by work between readings."""
import sqlite3
import sys
import time
import pathlib

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.adapters import probe as PR
from swarm.addons import reports as R
from swarm.core import quota as Q


class Route:
    QWIN_S = Q.QWIN_S
    meter_line = staticmethod(Q.meter_line)
    go_meter = staticmethod(Q.go_meter)
    _ts = staticmethod(Q._ts)
    lane_windows = staticmethod(Q.lane_windows)


def _wire_probe(cfg):
    PR.configure(quota=Q, load=lambda: cfg, lane_held=lambda *a, **k: False, providers=None, db="telemetry.db")


def test_quota_snapshot_forces_a_read_appends_history_and_sends_one_chrome_request(tmp_path):
    key = tmp_path / "omp.key"; key.write_text("k\n")
    now = 1798555200  # 2026-12-29 16:00Z
    cfg = {"lanes": {"omp": {"gateway": "stencil", "key": str(key), "plan_usd": 49.89, "plan_period": "month"},
                     "opendesign": {"gateway": "opendesign"},
                     "fireworks": {"gateway": "fireworks", "meter": "browser"}},
           "site": {"session_cli": "crss", "quota_session": "browser-meter"}}
    _wire_probe(cfg)
    (tmp_path / "METERS.md").write_text("omp weekly=5 plan=Core at=2026-12-29 15:00Z\n")
    calls, sent = [], []

    def opener(req, timeout=None):
        calls.append(req.full_url)
        return {"windows": {"rolling5h": {"usedFraction": 0.1, "resetsAt": now + 3600},
                            "weekly7d": {"usedFraction": 0.2, "resetsAt": now + 86400}},
                "plan": {"name": "Pro"}}

    out = PR.quota_snapshot(tmp_path, cfg, now=now, opener=opener, sleep=lambda s: None, send=sent.append)
    assert len(calls) == 1 and "stencil" in calls[0]
    assert "chrome: requested 2 page(s)" in out
    lines = [l for l in (tmp_path / "METERS.md").read_text().splitlines() if l.startswith("omp ")]
    assert len(lines) == 2 and "plan=Pro" in lines[-1] and "weekly=20" in lines[-1]
    assert len(sent) == 1 and sent[0][1:3] == ["send", "browser-meter"]
    msg = sent[0][3]
    assert "Read-only" in msg and "open-design.ai" in msg and "nexus.fireworks.ai" in msg


def test_chrome_request_without_a_configured_session_sends_nothing(tmp_path):
    cfg = {"lanes": {"fireworks": {"gateway": "fireworks", "meter": "browser"}}, "site": {"session_cli": "crss"}}
    _wire_probe(cfg)
    sent = []
    out = PR.chrome_request(tmp_path, cfg, send=sent.append)
    assert out == "chrome: no quota session configured" and sent == []


def _db(tmp_path):
    con = sqlite3.connect(tmp_path / "telemetry.db")
    con.executescript("CREATE TABLE jobs(lane TEXT, ended TEXT, ok INTEGER, success INTEGER, landed INTEGER,"
                      " tok_in_fresh INTEGER, tok_output INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER);")
    return con


def test_provider_value_uses_meter_change_over_work_and_matches_window_to_plan_period(tmp_path, monkeypatch):
    monkeypatch.setitem(R.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(R.PULSE, "routing", Route())
    con = _db(tmp_path)
    for ok, landed, fresh, out, cr in ((1, 1, 400, 100, 200), (0, 0, 600, 100, 300)):
        con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?)",
                    ("omp", "2026-12-29T14:30Z", ok, ok, landed, fresh, out, cr, 0))
    con.commit()
    (tmp_path / "METERS.md").write_text(
        "omp weekly=10 plan=Core at=2026-12-29 14:00Z\n"
        "omp weekly=14 plan=Core at=2026-12-29 15:00Z\n")
    conf = {"lanes": {"omp": {"gateway": "stencil", "provider": "omp", "plan_usd": 30, "plan_period": "month"}}}
    rows = R.provider_value_rows(conf, tmp_path, con=con, route=Route())
    row = rows[0]
    assert row["status"] == "measured" and row["window"] == "weekly" and row["jobs"] == 2 and row["landed"] == 1
    assert abs(row["plan_spend"] - 30 * 0.04 * 7 / 30) < 1e-9
    assert abs(row["usd_per_job"] - row["plan_spend"] / 2) < 1e-9
    assert abs(row["usd_per_landed"] - row["plan_spend"]) < 1e-9
    assert abs(row["usd_per_m_fresh"] - row["plan_spend"] * 1e6 / 1200) < 1e-6
    assert abs(row["usd_per_m_cache"] - row["plan_spend"] * 1e6 / 500) < 1e-6
    assert row["success_pct"] == 50.0


def test_provider_value_marks_unmeasured_on_no_meter_one_reading_reset_and_plan_change(tmp_path, monkeypatch):
    monkeypatch.setitem(R.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(R.PULSE, "routing", Route())
    con = _db(tmp_path); con.commit()
    (tmp_path / "METERS.md").write_text(
        "vercel monthly=10 at=2026-12-29 14:00Z\n"
        "commandcode weekly=40 at=2026-12-29 14:00Z\n"
        "commandcode weekly=3 at=2026-12-29 15:00Z\n"
        "go weekly=10 plan=OpenCode Go at=2026-12-29 14:00Z\n"
        "go weekly=14 plan=OpenCode Go at=2026-12-29 15:00Z\n"
        "go weekly=16 plan=OpenCode Max at=2026-12-29 15:30Z\n")
    conf = {"lanes": {"vercel": {"gateway": "vercel", "provider": "vercel", "plan_usd": 20, "plan_period": "month"},
                      "commandcode": {"gateway": "commandcode", "provider": "command code", "plan_usd": 10, "plan_period": "month"},
                      "godeepseek": {"gateway": "go", "provider": "opencode go", "plan_usd": 40, "plan_period": "month"},
                      "devin": {"gateway": "devin", "provider": "devin", "plan_usd": 20, "plan_period": "month"}}}
    rows = R.provider_value_rows(conf, tmp_path, con=con, route=Route())
    assert {r["lane"]: r["status"] for r in rows} == {"vercel": "unmeasured", "commandcode": "unmeasured",
                                                      "godeepseek": "unmeasured", "devin": "unmeasured"}
    text = "\n".join(R.provider_value_lines(rows))
    assert text.count("unmeasured") == 4 and "command code" in text and "opencode go" in text


def test_provider_value_reads_browser_meter_history_from_pool_usage(tmp_path, monkeypatch):
    monkeypatch.setitem(R.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(R.PULSE, "routing", Route())
    con = _db(tmp_path)
    con.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?)",
                ("fireworks", "2026-12-31T07:30Z", 1, 1, 1, 1000, 500, 200, 0))
    con.commit()
    t1, t2 = 1798700400, 1798704030
    (tmp_path / "POOL_USAGE.tsv").write_text(
        f"{t1}\tfireworks\t0\tmonthly=0.3200 session=0.0100\n"
        f"{t2}\tfireworks\t0\tmonthly=0.3400 session=0.0200\n")
    (tmp_path / "METERS.md").write_text(
        "fireworks monthly=34 daily=2 reset_monthly=2027-01-21T00:00Z reset_daily=2026-12-31T11:16Z at=2026-12-31 08:00Z\n")
    conf = {"lanes": {"fireworks": {"gateway": "fireworks", "meter": "browser", "provider": "fireworks",
                                    "plan_usd": 80, "plan_period": "month"}}}
    rows = R.provider_value_rows(conf, tmp_path, con=con, route=Route())
    row = rows[0]
    assert row["status"] == "measured" and row["window"] == "monthly" and row["jobs"] == 1
    assert abs(row["delta_pct"] - 2.0) < 1e-9
    assert abs(row["plan_spend"] - 80 * 0.02) < 1e-9


def test_save_provider_value_opens_with_the_result_table(tmp_path, monkeypatch):
    monkeypatch.setitem(R.PULSE, "ROOT", tmp_path)
    monkeypatch.setitem(R.PULSE, "routing", Route())
    rows = [dict(lane="x", provider="x", plan="$10/month", window="monthly", status="unmeasured")]
    out = tmp_path / "VALUE_PER_PROVIDER.md"
    R.save_provider_value(rows, {}, tmp_path, out=out)
    lines = out.read_text().splitlines()
    assert lines[0].startswith("# Value per provider")
    assert lines[2].startswith("| provider | lane |") and "unmeasured" in lines[4]
    assert len(lines[4].strip("|").split("|")) == len(lines[2].strip("|").split("|"))


def test_committed_timer_pair_is_twice_daily_and_runs_the_reading_command():
    top = pathlib.Path(__file__).resolve().parents[1] / "timers"
    if not top.is_dir():
        import pytest
        pytest.skip("host timers are private; the public export has none")
    timer, service = (top / "swarm-quota-value.timer").read_text(), (top / "swarm-quota-value.service").read_text()
    assert "OnCalendar=*-*-* 04,16:00:00" in timer and "Unit=swarm-quota-value.service" in timer
    assert "ExecStart=%h/.local/bin/swarm quota-value --read" in service and "Type=oneshot" in service
