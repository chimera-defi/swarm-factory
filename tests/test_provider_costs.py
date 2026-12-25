"""Provider balances: what swarm costbench reads and when a short runway warns."""
import datetime as dt

from swarm.addons import operator as O

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 18, 7, 0, tzinfo=UTC)

def test_usage_rows_days_observed_short_history():
    now = dt.datetime(2026, 12, 18, 7, 0, tzinfo=UTC)
    days = [("2026-12-17", 1.0), ("2026-12-18", 0.5)]   # two days reported: 7-day burn divides by 2, not 7
    u = O.usage_rows(days, now)
    assert u["days_observed_7d"] == 2 and u["spend_7d_usd"] == 1.5, u
    assert O.usage_rows([], now)["days_observed_7d"] == 0


def test_runway_flags_short_prepaid_balance():
    ts = "2026-12-18T06:30:00+00:00"
    prov = "".join(f"{ts}\t{p}\t{m}\t{v}\turl\n" for p, m, v in [
        ("agent37", "balance_usd", "2.25"), ("agent37", "spend_7d_usd", "3.0"), ("agent37", "days_observed_7d", "2"),
        ("hamster", "balance_usd", "50"), ("hamster", "spend_7d_usd", "7.0"), ("hamster", "days_observed_7d", "7"),
    ])
    warn = O.runway_warnings(prov, NOW)
    assert len(warn) == 1 and warn[0].startswith("agent37 1.5 days left"), warn
    # zero burn and stale rows never warn
    assert O.runway_warnings(prov.replace("3.0", "0.0"), NOW) == []
    assert O.runway_warnings(prov, NOW + dt.timedelta(hours=4)) == []


def test_go_rows_carry_resets_at():
    rows = O.go_rows({"rolling": {"percent": 5, "resetsAt": "2026-12-20T20:00:00Z", "status": "ok"}})
    assert rows == {"go_rolling_used_pct": 5, "go_rolling_resets_at": "2026-12-20T20:00:00Z"}, rows
