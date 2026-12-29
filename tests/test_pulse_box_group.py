"""ASKS 830 step 3: grouped-vs-ungrouped box cost surfaces in swarm pulse and stats."""
import datetime as dt
import json, sqlite3
import pytest
from swarm.addons import pulse as P
from swarm.addons import scorecard
from swarm.addons import views as V
from swarm.core import telemetry as T


@pytest.fixture
def iso_root(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    return tmp_path


def seed_box_group(con, ended):
    rows = [
        ("1", "g-one", "fw", ended, "box", "agent37", "g-one", 90.0, 100, 50, 1),
        ("2", "g-two", "fw", ended, "box", "agent37", "g-one", 90.0, 200, 100, 0),
        ("3", "solo", "fw", ended, "box", "ssh", "", 30.0, 50, 25, 1),
    ]
    con.executemany("INSERT INTO jobs (id,job,lane,ended,where_run,box_provider,group_id,setup_s,tok_in_fresh,tok_output,landed) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()


def test_pulse_box_group_lines_split_grouped_and_ungrouped(iso_root):
    con = T.connect()
    ended = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    seed_box_group(con, ended)
    lines = P.box_group_lines(con)
    text = "\n".join(lines)
    assert "grouped" in text and "ungrouped" in text
    grouped = next(l for l in lines if l.startswith("grouped"))
    assert grouped.split()[1] == "2" and "45.0" in grouped and "450.0" in grouped and "66.7" in grouped
    ungrouped = next(l for l in lines if l.startswith("ungrouped"))
    assert ungrouped.split()[1] == "1" and "30.0" in ungrouped and "75.0" in ungrouped and "33.3" in ungrouped
    con.close()


def test_pulse_box_group_lines_missing_view_says_old_db(tmp_path):
    con = sqlite3.connect(tmp_path / "bare.db")
    lines = P.box_group_lines(con)
    assert lines == ["box groups: view missing (old db)"]
    con.close()


def test_stats_view_carries_box_group_json(iso_root, capsys):
    con = T.connect()
    ended = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    seed_box_group(con, ended)
    con.close()
    V.stats_view(T, scorecard.SUMCOLS, "7d", None, None)
    out = json.loads(capsys.readouterr().out)
    assert out["box_group"] and any(r["grouping"] == "grouped" and r["covered_jobs"] == 2 and r["coverage_pct"] == 100.0 for r in out["box_group"])
