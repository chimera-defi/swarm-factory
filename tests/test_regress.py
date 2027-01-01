"""Regression alarms: baseline vs drop, noise, missing data, over budget, one message per 24h."""
import datetime as dt

import pytest

from swarm.addons import regress as reg

UTC = dt.timezone.utc
HOUR = 3600


def ts(hours_ago):
    return int((dt.datetime.now(UTC).timestamp() // HOUR - hours_ago) * HOUR)


def synth(root, metric, values):
    """values: {hours_ago: value} hourly rows backfilled to 7 days where absent."""
    rows = reg.read_rows(root)
    base = {}
    for h in range(1, 168):
        base[h] = values.get("base", 80.0)
    base.update(values.get("hist", {}))
    for h, v in base.items():
        rows.append((ts(h), metric, float(v)))
    reg.write_rows(root, rows)


def test_a_7day_baseline_with_a_drop_alerts_once(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "land6h_pct"
    hist = {2: 30.0, 1: 25.0}   # two bad samples in a row
    synth(root, metric, {"base": 80.0, "hist": hist})
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 25.0 if m["name"] == metric else None)
    comp = reg.compare(root, dt.datetime.now(UTC).timestamp())
    assert comp[metric]["bad_last_hour"] or comp[metric]["bad_24h"]
    sent = []
    reg.send_alerts(root, dt.datetime.now(UTC).timestamp(), comp, send=lambda s, t: sent.append(t) or True)
    assert sent, "the drop alerts"
    n = len(sent)
    reg.send_alerts(root, dt.datetime.now(UTC).timestamp(), comp, send=lambda s, t: sent.append(t) or True)
    assert len(sent) == n, "second run within 24h stays silent"


def test_noise_does_not_alert(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "land6h_pct"
    synth(root, metric, {"base": 80.0, "hist": {2: 78.0, 1: 79.0}})
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 79.0 if m["name"] == metric else None)
    comp = reg.compare(root, dt.datetime.now(UTC).timestamp())
    assert not comp[metric]["flagged"]
    sent = []
    reg.send_alerts(root, dt.datetime.now(UTC).timestamp(), comp, send=lambda s, t: sent.append(t) or True)
    assert not sent


def test_missing_data_is_reported_missing(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "nonok_share"
    monkeypatch.setattr(reg, "measure", lambda r, now, m: None)
    comp = reg.compare(root, dt.datetime.now(UTC).timestamp())
    assert comp[metric]["missing"]
    assert not comp[metric]["flagged"]
    lines = reg.flagged_lines(str(root), dt.datetime.now(UTC).timestamp())
    assert any("MISSING" in l and metric in l for l in lines)


def test_over_budget_pass_alerts(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "train_pass_s"
    synth(root, metric, {"base": 300.0})
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 5000.0 if m["name"] == metric else None)
    comp = reg.compare(root, dt.datetime.now(UTC).timestamp())
    assert comp[metric]["over_budget"] and comp[metric]["flagged"]
    sent = []
    reg.send_alerts(root, dt.datetime.now(UTC).timestamp(), comp, send=lambda s, t: sent.append(t) or True)
    assert sent


def test_train_pass_and_fill_yield_parse_logs(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    (root / "OPS_LOOP.log").write_text(
        "12-28 05:01Z\ttrain\ttook 5128.6s cpu 945.9s\n"
        "12-28 06:14Z\ttrain\ttook 4203.5s\n"
        "12-28 06:58Z\trefill\trows 3: refill-1082-12280656 refill-1084-12280656 refill-1086-12280656\n"
        "12-28 06:59Z\tstanding_fill\tqueue 11 below floor 192; queued 0; gates refused: due=69\n"
        "12-28 06:59Z\tsupply\tsupply queued nothing; gates refused: want=26\n")
    now = dt.datetime(2026, 12, 28, 7, 30, tzinfo=UTC).timestamp()
    lo, hi = now - 7200, now
    assert reg.train_pass(root, lo, hi) == 4203.5
    assert reg.fill_yield(root, lo, hi) == 3


def test_train_pass_and_fill_yield_across_new_year(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    (root / "OPS_LOOP.log").write_text(
        "12-31 23:30Z\ttrain\ttook 1111.0s\n"
        "12-31 23:40Z\trefill\trows 2: a b\n"
        "01-01 00:15Z\ttrain\ttook 2222.0s\n"
        "01-01 00:25Z\trefill\trows 3: c d e\n")
    dec = dt.datetime(2026, 12, 31, 23, tzinfo=UTC).timestamp()
    jan = dt.datetime(2027, 1, 1, 1, tzinfo=UTC).timestamp()
    assert reg.train_pass(root, dec, jan) == 2222.0
    assert reg.fill_yield(root, dec, jan) == 5
    midnight = dt.datetime(2027, 1, 1, 0, tzinfo=UTC).timestamp()
    assert reg.train_pass(root, dec, midnight) == 1111.0
    assert reg.fill_yield(root, dec, midnight) == 2
    assert reg.train_pass(root, midnight, jan) == 2222.0
    assert reg.fill_yield(root, midnight, jan) == 3


def test_regress_to_site_setting_is_read(monkeypatch):
    from swarm.core import config as conf
    monkeypatch.setattr(conf, "_block", lambda name: {"regress_to": "swarm-status"})
    assert conf.site("regress_to") == "swarm-status"
    monkeypatch.setattr(conf, "_block", lambda name: {})
    assert conf.site("regress_to") == ""


def test_configured_recipient_is_messaged_and_a_failed_send_does_not_cool(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "land6h_pct"
    synth(root, metric, {"base": 80.0, "hist": {2: 30.0, 1: 25.0}})
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 25.0 if m["name"] == metric else None)
    monkeypatch.setattr(reg._config, "site", lambda key: "swarm-status" if key == "regress_to" else "")
    from swarm.core import notify, settings
    monkeypatch.setattr(settings, "session_cli", lambda: "crss")
    now = dt.datetime.now(UTC).timestamp()
    comp = reg.compare(root, now)
    monkeypatch.setattr(notify, "crss_send", lambda crss, kind, session, text, timeout=20: 0)
    reg.send_alerts(root, now, comp)
    assert reg.alert_state(root) == {}, "an unsent alert must not start the 24h cooldown"
    sent = []
    monkeypatch.setattr(notify, "crss_send", lambda crss, kind, session, text, timeout=20: sent.append((session, text)) or 1)
    reg.send_alerts(root, now, comp)
    assert sent and sent[0][0] == "swarm-status", "the configured recipient gets the alert"
    assert reg.alert_state(root).get(metric)


def test_latest_hour_counted_once_and_hour_24_kept(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "land6h_pct"
    rows = []
    for h in range(1, 193):
        rows.append((ts(h), metric, 20.0 if (3 <= h <= 13 or h == 24) else 80.0))
    reg.write_rows(root, rows)
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 80.0 if m["name"] == metric else None)
    comp = reg.compare(root, dt.datetime.now(UTC).timestamp())
    rec = comp[metric]
    assert rec["agg24"] == 50.0, rec       # each closed bucket once, the hour-24 bucket kept
    assert rec["bad_24h"] and rec["flagged"]


def test_backfill_from_an_empty_log_adds_no_zero_rows(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    (root / "OPS_LOOP.log").write_text("")
    assert reg.backfill(str(root), dt.datetime.now(UTC).timestamp()) == []
    assert not (root / "REGRESS.tsv").exists()


def test_dry_run_writes_no_rows_and_no_state(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    (root / "OPS_LOOP.log").write_text("")
    reg.run(root=str(root), now=dt.datetime.now(UTC).timestamp(), dry=True)
    assert not (root / "REGRESS.tsv").exists()
    assert not (root / "REGRESS_ALERTS.json").exists()


def test_work_size_measured_once_per_hourly_row(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    base = int(dt.datetime.now(UTC).timestamp() // HOUR) * HOUR
    reg.write_rows(root, [(base - 5 * HOUR, "land6h_pct", 80.0)])
    du = []
    monkeypatch.setattr(reg, "work_gb", lambda r: du.append(1) or 1.5)
    reg.run(root=str(root), now=base + 60)
    assert len(du) == 1, "one work/ measure for the new hourly row"
    reg.run(root=str(root), now=base + 120)
    assert len(du) == 1, "the stored hourly row is reused, not remeasured on a later tick"


def test_over_budget_alert_and_top_line_say_over_budget_not_baseline_none(tmp_path, monkeypatch):
    root = tmp_path / "swarm"; root.mkdir()
    metric = "train_pass_s"
    synth(root, metric, {"base": 300.0})
    monkeypatch.setattr(reg, "measure", lambda r, now, m: 5000.0 if m["name"] == metric else None)
    now = dt.datetime.now(UTC).timestamp()
    comp = reg.compare(root, now)
    sent = []
    reg.send_alerts(root, now, comp, send=lambda s, t: sent.append(t) or True)
    assert sent and "over budget 4400 s (value 5000, budget 600)" in sent[0], sent
    assert "baseline None" not in sent[0]
    rows = reg.read_rows(root)
    rows.append((ts(1), metric, 5000.0))
    reg.write_rows(root, rows)
    lines = reg.flagged_lines(str(root), now)
    assert any(metric in l and "over budget 4400 s (value 5000, budget 600)" in l for l in lines), lines


def test_flagged_line_stays_on_the_status_view_when_the_hourly_pass_is_late(tmp_path, monkeypatch):
    """The ops pass can run over an hour behind; a flagged regression must not vanish meanwhile."""
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(reg, "pass_budget", lambda r, conf=None: 600.0)
    metric = "train_pass_s"
    reg.write_rows(root, [(ts(3), metric, 5000.0)])
    lines = reg.flagged_lines(str(root), dt.datetime.now(UTC).timestamp(), only_flagged=True)
    assert any(metric in l and "over budget" in l for l in lines), lines


def test_regress_reads_telemetry_ready_so_a_missing_db_exits_usual_way(tmp_path, monkeypatch):
    from swarm import cli
    from swarm.core import telemetry
    (tmp_path / "REGRESS.tsv").write_text("")
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(telemetry, "ROOT", tmp_path)
    monkeypatch.setattr(telemetry, "installed", lambda: False)
    monkeypatch.setattr("sys.argv", ["swarm", "regress"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert "no telemetry in" in str(e.value.code)
