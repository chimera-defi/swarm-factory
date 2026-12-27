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


def test_costbench_reads_only_configured_providers(tmp_path, monkeypatch):
    calls, keyfile = [], tmp_path / "key"
    keyfile.write_text("k")
    monkeypatch.setattr(O.time, "sleep", lambda s: None)
    monkeypatch.setattr(O.urllib.request, "urlopen", lambda req, timeout: calls.append(req.full_url) or (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(O.config, "load", lambda: {"lanes": {"mine": {"gateway": "own"}}})
    O.read_providers(NOW.isoformat(), tmp_path / "costs.tsv")
    assert calls == []
    monkeypatch.setattr(O.config, "load", lambda: {"lanes": {"mine": {"gateway": "prime", "key": f"file:{keyfile}"}}})
    O.read_providers(NOW.isoformat(), tmp_path / "costs.tsv")
    assert calls == [O.PRIME_WALLET]


def test_go_rows_carry_resets_at():
    rows = O.go_rows({"rolling": {"percent": 5, "resetsAt": "2026-12-20T20:00:00Z", "status": "ok"}})
    assert rows == {"go_rolling_used_pct": 5, "go_rolling_resets_at": "2026-12-20T20:00:00Z"}, rows


def test_zen_provider_without_balance_api_records_daily_spend(tmp_path):
    """The pay-as-you-go provider with no balance API (zen) gets daily spend rows from served jobs in telemetry.db."""
    import sqlite3
    root = tmp_path / "swarm"; root.mkdir()
    db = root / "telemetry.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE lane_hist (lane TEXT, ts TEXT, provider_key TEXT, billing TEXT);"
                      "CREATE TABLE jobs (id TEXT, lane TEXT, provider_key TEXT, billing TEXT, ended TEXT, cost_usd REAL, cost_source TEXT);")
    con.execute("INSERT INTO lane_hist VALUES ('deepseek','2026-12-01T00:00Z','opencode zen','payg')")
    today = "2026-12-18"; yesterday = "2026-12-17"
    con.executemany("INSERT INTO jobs (id,lane,provider_key,billing,ended,cost_usd,cost_source) VALUES (?,?,?,?,?,?,?)", [
        ("a", "deepseek", None, "payg", f"{today}T10:00Z", 2.0, "estimated"),
        ("b", "deepseek", None, "payg", f"{today}T11:00Z", 1.0, "estimated"),
        ("c", "deepseek", None, "payg", f"{yesterday}T10:00Z", 4.0, "estimated"),
        ("d", "other", "opencode zen", "payg", f"{today}T10:00Z", 99.0, "unknown"),
        ("e", "deepseek", None, "payg", f"{today}T12:00Z", None, None),
    ])
    con.commit(); con.close()
    out = root / "provider_costs.tsv"
    ts = "2026-12-18T07:00:00+00:00"
    O.zen_spend_rows(root, ts, out)
    text = out.read_text()
    assert "\tzen\tspend_today_usd\t3.0\ttelemetry.db\n" in text, text
    assert "\tzen\tspend_7d_usd\t7.0\ttelemetry.db\n" in text, text
    assert "\tzen\tdays_observed_7d\t2\ttelemetry.db\n" in text, text
    assert "\tzen\tunpriced_jobs_7d\t2\ttelemetry.db\n" in text, text
