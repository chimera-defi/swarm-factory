"""core.quota: quota window parsing, reset math, targets and Go meter readings."""
import calendar
import pathlib
import sys

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import quota as Q  # noqa: E402


NOW = calendar.timegm((2026, 12, 23, 12, 0, 0))   # Wednesday


@pytest.mark.parametrize("r,lane,want", [
    ({}, None, 0.25),
    ({}, "missing", 0.25),
    ({"lanes": {"x": {"quota_target": 0.4}}}, "x", 0.4),
    ({"lanes": {"x": {"target_pct": 30}}}, "x", 0.3),
    ({"lanes": {"x": {"target": "0.2"}}}, "x", 0.2),
    ({"lanes": {"x": {"quota_target": 0}}}, "x", 0.0),
    ({"lanes": {"x": {"quota_target": -1}}}, "x", 0.0),
    ({"lanes": {"x": {"quota_target": "bad"}}}, "x", 0.25),
    ({"quota_target": 0.11}, "x", 0.11),
    ({"target_pct": 25}, "x", 0.25),
    ({"fair": {"target": 0.33}}, "x", 0.33),
    ({"fair_share": {"target": 0.44}}, "x", 0.44),
    ({"quota": {"target_pct": 0.55}}, "x", 0.55),
    ({"quota": {"quota_target": 0.66}}, "x", 0.66),
    ({"quota": {"target": 0.77}}, "x", 0.77),
    ({"quota": {"flat_target": 0.88}}, "x", 0.88),
    ({"quota_target": 120}, "x", 1.2),
])
def test_quota_target_all_key_spellings(r, lane, want):
    assert Q.quota_target(r, lane) == pytest.approx(want)


def test_quota_target_lane_overrides_file_and_first_file_key_wins():
    R = {"lanes": {"x": {"quota_target": 0.4, "target": 0.9}},
         "quota_target": 0.1, "target_pct": 0.2,
         "fair": {"target": 0.3}, "fair_share": {"target": 0.35},
         "quota": {"target_pct": 0.45, "quota_target": 0.5, "target": 0.55, "flat_target": 0.6}}
    assert Q.quota_target(R, "x") == pytest.approx(0.4)
    R.pop("lanes")
    assert Q.quota_target(R, "x") == pytest.approx(0.1)
    R.pop("quota_target")
    assert Q.quota_target(R, "x") == pytest.approx(0.2)
    R.pop("target_pct")
    assert Q.quota_target(R, "x") == pytest.approx(0.3)
    R.pop("fair")
    assert Q.quota_target(R, "x") == pytest.approx(0.35)
    R.pop("fair_share")
    assert Q.quota_target(R, "x") == pytest.approx(0.45)


def test_next_window_reset_rolling_uses_window_length_and_read_time():
    assert Q.next_window_reset({"kind": "5h", "resets": "rolling"}, NOW) == NOW + 5 * 3600
    assert Q.next_window_reset({"kind": "5h", "resets": "rolling"}, NOW, read_at=1000) == 1000 + 5 * 3600
    assert Q.next_window_reset({"kind": "rolling", "resets": "rolling"}, NOW) == NOW + 5 * 3600
    assert Q.next_window_reset({"kind": "daily", "resets": "rolling"}, NOW) == NOW + 86400


def test_next_window_reset_fixed_times_weekday_and_month_day():
    daily = Q.next_window_reset({"kind": "daily", "resets": "fixed 09:00Z"}, NOW)
    assert daily == calendar.timegm((2026, 12, 24, 9, 0, 0))
    weekly = Q.next_window_reset({"kind": "weekly", "resets": "mon 09:00Z"}, NOW)
    assert weekly == calendar.timegm((2026, 12, 28, 9, 0, 0))
    monthly = Q.next_window_reset({"kind": "monthly", "resets": "1 00:00Z"}, NOW)
    assert monthly == calendar.timegm((2027, 1, 1, 0, 0, 0))
    # already past today's fixed time rolls to the next day
    assert Q.next_window_reset({"kind": "daily", "resets": "13:00Z"}, NOW) == calendar.timegm((2026, 12, 23, 13, 0, 0))


def test_lane_windows_come_from_its_keys_or_its_reset_never_from_its_name():
    explicit = {"windows": [{"kind": "weekly", "resets": "mon 09:00Z"},
                            {"days": "mon-fri", "utc": "01:00-04:00", "price_mult": 2.0}]}
    assert Q.lane_windows("other", explicit) == [{"kind": "weekly", "resets": "mon 09:00Z"}]
    two = {"quota_windows": [{"kind": "daily", "resets": "09:00Z"}, {"kind": "weekly"}]}
    assert Q.lane_windows("x", two) == [{"kind": "daily", "resets": "09:00Z"}, {"kind": "weekly", "resets": "rolling"}]
    assert Q.lane_windows("x", {"reset": "rolling:18000"}) == [{"kind": "5h", "resets": "rolling"}]
    assert Q.lane_windows("x", {"reset": "weekly:mon"}) == [{"kind": "weekly", "resets": "rolling"}]
    assert Q.lane_windows("x", {}) == [{"kind": "daily", "resets": "rolling"}]
    assert Q.lane_windows("x", {"windows": [{"kind": "daily"}]}) == [{"kind": "daily", "resets": "rolling"}]


def test_quota_windows():
    ws = lambda *kinds: {"model": "x/m", "quota_windows": [{"kind": k, "resets": "rolling"} for k in kinds]}
    assert Q.quota_windows(ws("5h", "monthly"), "x") == [
        {"kind": "5h", "resets": "rolling"}, {"kind": "monthly", "resets": "rolling"}]
    assert [w["kind"] for w in Q.quota_windows(ws("rolling", "weekly", "monthly"), "x")] == ["5h", "weekly", "monthly"]
    assert Q.quota_windows({"plan_usd": 20}) == [{"kind": "daily", "resets": "fixed 00:00Z"}], "a plan that names no window has a daily one"


@pytest.mark.parametrize("lane, kind, paid", [
    ({"billing": "free"}, "free", False), ({"billing": "payg"}, "payg", True), ({"billing": "plan"}, "flat", False),
    ({"free": True}, "free", False), ({"paid": True}, "payg", True), ({"fallback": True}, "payg", True), ({}, "other", False),
    ({"gateway": "freeway", "billing": "payg"}, "payg", True)])
def test_what_a_lane_costs_is_read_from_its_keys_never_from_its_name(lane, kind, paid):
    for name in ("free", "prime", "x"):
        assert (Q.lane_kind(lane, name), Q.lane_is_paid(lane, name)) == (kind, paid)


def test_go_meter_fresh_stale_held_and_relative_resets():
    line = ("go rolling=0% weekly=40% monthly=20% "
            "reset_weekly=2026-12-25T12:00Z reset_monthly=2026-12-31T00:00Z "
            "at=2026-12-23T11:00Z")
    m = Q.go_meter(None, now=NOW, text=line)
    assert m["used"] == {"rolling": 0.0, "weekly": 40.0, "monthly": 20.0}
    assert m["remaining"] == {"rolling": 100.0, "weekly": 60.0, "monthly": 80.0}
    assert m["resets"]["weekly"] == calendar.timegm((2026, 12, 25, 12, 0, 0))
    assert m["resets"]["monthly"] == calendar.timegm((2026, 12, 31, 0, 0, 0))
    assert m["at"] == NOW - 3600 and m["dated"] is True and m["stale"] is False and m["held"] is False
    summ = Q.go_summary(m)
    assert "weekly 40% used, 60% remaining, resets" in summ and "monthly 20% used, 80% remaining" in summ

    old = Q.go_meter(None, now=NOW, text=line.replace("at=2026-12-23T11:00Z", "at=2026-12-23T09:00Z"))
    assert old["stale"] is True
    undated = Q.go_meter(None, now=NOW, text="go weekly=40 at=11:00Z")
    assert undated["dated"] is False and undated["stale"] is True
    held = Q.go_meter(None, now=NOW, text=line + " (held)")
    assert held["held"] is True
    rel = Q.go_meter(None, now=NOW, text="go weekly=10 weekly resets in 2 days at=2026-12-23T11:00Z")
    assert rel["resets"]["weekly"] == NOW + 2 * 86400
    assert Q.go_meter(None, now=NOW, text="") is None
    assert Q.go_meter(None, now=NOW) is None


def test_go_meter_reads_file_and_uses_mtime_when_undated(tmp_path):
    p = tmp_path / "METERS.md"
    p.write_text("go weekly=40 monthly=20 at=2026-12-23T11:00Z\n")
    import os
    os.utime(p, (NOW - 3600, NOW - 3600))
    m = Q.go_meter(p, now=NOW)
    assert m["used"]["weekly"] == 40.0 and m["stale"] is False
    p.write_text("go weekly=40\n")
    os.utime(p, (NOW - 60, NOW - 60))
    m = Q.go_meter(p, now=NOW)
    assert m["at"] == pytest.approx(NOW - 60, abs=1) and m["dated"] is False and m["stale"] is True
    assert Q.go_meter(tmp_path / "missing.md", now=NOW) is None


def test_reset_s_parses_banners_and_iso_timestamps(swarm_stack):
    import time
    st = swarm_stack({"free": {"tool": "opencode", "model": "x/y", "cap": 1, "cost": "free", "gateway": "direct", "privacy": "any", "time_limit_s": 60}})
    run = st.load("run")

    assert run.reset_s("reset in 1 hour 2 minutes") == 3720
    assert run.reset_s("in 16 seconds") == 16
    assert run.reset_s("in 3 minutes") == 180
    assert run.reset_s("Reached free model rate limit, reset in 1 minute") == 60
    assert run.reset_s("no text here") is None
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7200))
    assert 7100 < run.reset_s(f"Your limit resets at {iso}.") <= 7200, run.reset_s(f"Your limit resets at {iso}.")
    assert run.reset_s("resets at not-a-date") is None
    assert run.reset_s("log in to continue") is None
    assert run.reset_s("") is None
    two = ("Reached free model rate limit. Your limit will reset in 4 minutes (at 02:01 UTC).\n"
           "Reached free model rate limit. Your limit will reset in 23 minutes (at 03:01 UTC).")
    assert run.reset_s(two) == 1380, run.reset_s(two)
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    assert 3500 < run.reset_s(f"resets at {iso}. resets at {later}.") <= 3600, run.reset_s(f"resets at {iso}. resets at {later}.")


def test_vercel_used_windows_pass_share_and_paid(swarm_stack, monkeypatch):
    st = swarm_stack({"gV": {"tool": "opencode", "model": "x/y", "cap": 1, "cost": "plan", "gateway": "direct", "privacy": "any", "time_limit_s": 60}})
    run = st.load("run")
    pools = st.load("swarm.core.pools")

    def used(body, L=None):
        monkeypatch.setattr(pools, "PAID", {})
        monkeypatch.setattr(pools, "BAL", {})
        return run.vercel_used("gV", body, L or {})

    body = {"balance": "95.50", "token_pass": {"remaining": "12.34", "resets_at": "2026-12-01T00:00:00.000Z",
            "window": {"limit": "4.00", "used": "1.25", "started_at": "2026-11-15T12:00:00.000Z", "resets_at": "2026-11-15T17:00:00.000Z"}},
            "total_used": "4.50"}
    u = used(body)
    assert abs(u["window5h"] - 1.25 / 4.0) < 1e-9
    assert abs(u["pass"] - (1 - 12.34 / 20.0)) < 1e-9

    body2 = {"balance": "5", "token_pass": {"remaining": "0.9134"}, "total_used": "14.0"}
    u2 = used(body2, {"plan_usd": 5})
    assert abs(u2["pass"] - (1 - 0.9134 / 5.0)) < 1e-9
    assert u2["pass"] > 0.8
    assert pools.PAID.get("gV") == round(14.0 - (5 - 0.9134), 2)

    u3 = used({"token_pass": {"remaining": "4.0", "window": {"limit": "0", "used": "0"}}, "total_used": "0"})
    assert u3 == {}


def test_a_prepaid_balance_about_to_run_out_is_flagged():
    import datetime as dt
    from swarm.addons import operator
    now = dt.datetime(2026, 12, 18, 7, 0, tzinfo=dt.timezone.utc)
    rows = "".join(f"2026-12-18T06:30:00+00:00\t{p}\t{m}\t{v}\turl\n" for p, m, v in (
        ("agent37", "balance_usd", "2.25"), ("agent37", "spend_7d_usd", "3.0"), ("agent37", "days_observed_7d", "2"),
        ("hamster", "balance_usd", "50"), ("hamster", "spend_7d_usd", "7.0"), ("hamster", "days_observed_7d", "7")))
    warn = operator.runway_warnings(rows, now)
    assert len(warn) == 1 and warn[0].startswith("agent37 1.5 days left"), warn


def test_costbench_usage_rows_and_latest():
    import datetime as dt
    from swarm.addons import operator
    now = dt.datetime(2026, 12, 18, 7, 0, tzinfo=dt.timezone.utc)
    got = operator.usage_rows([("2026-12-17", 1.25), ("2026-12-18", 3.0)], now)
    assert got == {"spend_today_usd": 3.0, "spend_7d_usd": 4.25, "spend_30d_usd": 4.25, "days_observed_7d": 2}
    prov = (
        "2026-12-18T06:30:00+00:00\tagent37\tspend_today_usd\t4.25\turl\n"
        "2026-12-18T01:00:00+00:00\thamster\tbalance_usd\t50.0\turl\n"
    )
    assert operator.latest(prov, "agent37", "spend_today_usd", now) == 4.25
    assert operator.latest(prov, "hamster", "balance_usd", now) is None   # older than 3 h


def test_write_meter_line_concurrent_calls_keep_every_lane(tmp_path, monkeypatch):
    import pathlib
    import threading
    import time
    real_read = pathlib.Path.read_text

    def slow_read(self, *a, **k):
        text = real_read(self, *a, **k)
        if self.name == "METERS.md":
            time.sleep(0.2)
        return text

    monkeypatch.setattr(pathlib.Path, "read_text", slow_read)
    start, errors = threading.Barrier(2), []

    def go(lane):
        try:
            start.wait()
            Q.write_meter_line(tmp_path, lane, {"daily": 10}, now=NOW)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=go, args=(lane,)) for lane in ("alpha", "beta")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    text = (tmp_path / "METERS.md").read_text()
    assert "alpha daily=10" in text and "beta daily=10" in text


def test_pay_as_you_go_lane_key_still_marks_a_payg_lane():
    assert Q.is_payg_lane({"pay_as_you_go": True})
