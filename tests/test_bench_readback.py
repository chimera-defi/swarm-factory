"""The daily per-lane bench readback: windowed lane_day rows only, charts from the same window, never all-time rows.

Hermetic: a temp telemetry.db with the lane_day view, no live state."""
import datetime as dt
import pathlib
import sqlite3
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.addons import bench
from swarm.core import telemetry_schema as S


def _fake(tmp_path):
    con = sqlite3.connect(tmp_path / "telemetry.db")
    con.executescript(S.SCHEMA)
    con.execute(S.VIEW)
    today = dt.datetime.now(dt.timezone.utc).date()
    def iso(d): return f"{d.isoformat()}T09:00Z"
    rows = [
        ("old|fw|1", "old", "fw", "m1", iso(today - dt.timedelta(days=30)), 300, 60, 1, 1, None, 100, 50, 0.01, 1),
        ("win|fw|1", "win", "fw", "m2", iso(today - dt.timedelta(days=1)), 600, 120, 1, 1, None, 200, 100, 0.02, 0),
        ("tod|dz|1", "tod", "dz", "m1", iso(today), 50, 10, 1, 1, None, 10, 5, 0.01, 1),
    ]
    con.executemany("INSERT INTO jobs (id,job,lane,model,ended,dur_s,wait_s,ok,success,fail_cause,tokens_in,tokens_out,cost_usd,landed) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    def query(sql, args=()):
        cur = con.execute(sql, args)
        return [d[0] for d in cur.description], cur.fetchall()
    import types
    return types.SimpleNamespace(query=query)


def test_bench_readback_is_windowed_rows_only(tmp_path):
    tm = _fake(tmp_path)
    rows = bench.bench_rows(tm, days=7)
    lanes_days = {(r["lane"], r["day"]) for r in rows}
    assert ("fw", (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=30)).isoformat()) not in lanes_days
    assert ("fw", (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()) in lanes_days
    assert ("dz", dt.datetime.now(dt.timezone.utc).date().isoformat()) in lanes_days
    cal = [(dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    charts = bench.bench_charts(rows, cal)
    assert any("dz" in l and "jobs" in l and l.endswith("█") for l in charts)
    assert not any((dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=30)).isoformat() in l for l in charts)


def test_bench_write_files_hold_windowed_rows_only(tmp_path):
    tm = _fake(tmp_path)
    md, tsv = bench.bench_write(tm, tmp_path / "out", days=7)
    old = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=30)).isoformat()
    body = md.read_text() + tsv.read_text()
    assert old not in body and "| day | lane | jobs |" in md.read_text() and "```text" in md.read_text()
    assert tsv.read_text().splitlines()[0] == "\t".join(bench._CELLS)
    assert any(l.split("\t")[1] == "dz" for l in tsv.read_text().splitlines()[1:])


def test_bench_view_and_cmd_bench_print_windowed_rows_and_charts(tmp_path, capsys, monkeypatch):
    import json, types
    tm = _fake(tmp_path)
    rows = bench.bench_rows(tm, days=7)
    bench.bench_view(tm, days=7, as_json=True)
    got = json.loads(capsys.readouterr().out)
    assert got["days"] == 7 and {(r["lane"], r["day"]) for r in got["rows"]} == {(r["lane"], r["day"]) for r in rows}
    assert all(r["day"] >= got["window"][0] for r in got["rows"])
    bench.bench_view(tm, days=7)
    out = capsys.readouterr().out
    assert "day\tlane\tjobs" in out and "fw" in out and "-- charts" in out

    from swarm import cli
    monkeypatch.setattr(cli, "_telemetry", tm)
    cli.cmd_bench(types.SimpleNamespace(days=7, lane=None, json=True))
    got = json.loads(capsys.readouterr().out)
    assert got["days"] == 7 and len(got["rows"]) == len(rows)


def test_chart_bar_columns_line_up_with_the_date_header():
    days = ["2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26", "2026-12-27"]
    rows = [{"day": "2026-12-21", "lane": "fw", "jobs": 1, "cost_usd": 0.0},
            {"day": "2026-12-27", "lane": "fw", "jobs": 2, "cost_usd": 0.0}]
    lines = bench.bench_charts(rows, days)
    head, jobs = lines[0], next(l for l in lines if l.startswith("fw") and " jobs " in l)
    assert head.index("12-27") + 4 == jobs.rindex(chr(0x2588))
    assert jobs.rindex(chr(0x2588)) != head.index("12-23")
