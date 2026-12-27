"""The daily per-lane bench readback: lane_day rows inside the window only, then per-lane charts over the same windowed rows."""
import collections
import datetime as dt
import json
import pathlib
import sys

BENCH_COLS = ("day", "lane", "jobs", "ok_pct", "success_pct", "nochange_pct", "cost_usd", "tokens_in", "tokens_out",
              "lands", "land_pct", "avg_run_s", "avg_wait_s", "success")
_CELLS = ("day", "lane", "jobs", "ok%", "succ%", "nochg%", "$cost", "tok", "lands", "land%", "run_s", "wait_s", "$/succ")
_SPARK = "▁▂▃▄▅▆▇█"


def _query_or_exit(telemetry, sql, args=()):
    try:
        return telemetry.query(sql, args)
    except Exception as e:
        print(f"swarm bench: {type(e).__name__}: {e}", file=sys.stderr)
        raise SystemExit(2)


def _window(days):
    today = dt.datetime.now(dt.timezone.utc).date()
    return [(today - dt.timedelta(days=i)).isoformat() for i in range(max(1, days) - 1, -1, -1)]


def bench_rows(telemetry, days=7, lane=None):
    """Daily per-lane bench rows from the lane_day view: UTC day buckets inside the window only, never all-time rows."""
    cal = _window(days)
    sql = "SELECT " + ", ".join(BENCH_COLS) + " FROM lane_day WHERE day>=? AND day<=?"
    args = [cal[0], cal[-1]]
    if lane:
        sql += " AND lane=?"; args.append(lane)
    cols, rows = _query_or_exit(telemetry, sql + " ORDER BY day, lane", args)
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        d["tokens"] = (d["tokens_in"] or 0) + (d["tokens_out"] or 0)
        d["usd_per_success"] = round((d["cost_usd"] or 0) / d["success"], 4) if d["cost_usd"] and d["success"] else None
        out.append(d)
    return out


def bench_charts(rows, days):
    """Per-lane ASCII sparklines over the window's calendar days: jobs and cost_usd, scaled to the window max of each series."""
    by_lane = collections.defaultdict(dict)
    for r in rows: by_lane[r["lane"]][r["day"]] = r
    lines = [" " * 21 + " ".join(d[5:] for d in days)]
    for lane in sorted(by_lane):
        for key in ("jobs", "cost_usd"):
            series = [(d, (by_lane[lane].get(d) or {}).get(key)) for d in days]
            vals = [v for _d, v in series if v]
            mx = max(vals) if vals else 1
            cells = " ".join(f"{'-' if v is None else ('·' if not v else _SPARK[min(7, round(7.0 * v / mx))]):>5}" for _d, v in series)
            lines.append(f"{lane:11} {key:8} {cells}")
    return lines


def _fields(r):
    return (r["day"], r["lane"], r["jobs"], r["ok_pct"], r["success_pct"], r["nochange_pct"], r["cost_usd"], r["tokens"], r["lands"],
            r["land_pct"], r["avg_run_s"], r["avg_wait_s"], r["usd_per_success"])


def bench_view(telemetry, days=7, lane=None, as_json=False):
    """The daily per-lane bench readback: lane_day rows inside the window, then per-lane charts over the same windowed rows."""
    rows = bench_rows(telemetry, days, lane)
    cal = _window(days)
    if as_json:
        print(json.dumps({"days": days, "window": [cal[0], cal[-1]], "rows": rows})); return
    if not rows:
        print(f"bench: no lane_day rows{' for ' + lane if lane else ''} in the window"); return
    print("\t".join(_CELLS))
    for r in rows:
        print("\t".join("" if v is None else str(v) for v in _fields(r)))
    print("-- charts (windowed rows only; · zero, ▁..█ scaled to the window max, - no value that day) --")
    print("\n".join(bench_charts(rows, cal)))


def bench_write(telemetry, out, days=7):
    """out/LANE_BENCH.md and out/LANE_BENCH.tsv from the same windowed lane_day rows and charts as `swarm bench`; no model calls."""
    out = pathlib.Path(out); out.mkdir(parents=True, exist_ok=True)
    rows, cal = bench_rows(telemetry, days), _window(days)
    cell = lambda v: "" if v is None else str(v)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    md = ["# Lane bench (daily, windowed)", "",
          f"as of {now}; window {cal[0]}..{cal[-1]} ({len(cal)} UTC days); source lane_day view of the telemetry store, windowed rows only.",
          "Refreshed by the ops tick (duty `lane_bench`, once per UTC day) and by `swarm bench --out DIR`; no model calls.", ""]
    md += ["| " + " | ".join(_CELLS) + " |", "|" + "---|" * len(_CELLS), *("| " + " | ".join(cell(v) for v in _fields(r)) + " |" for r in rows)]
    md += ["", "```text", *bench_charts(rows, cal), "```"] if rows else ["", "no lane_day rows in the window"]
    tsv = "\t".join(_CELLS) + "\n" + "".join("\t".join(cell(v) for v in _fields(r)) + "\n" for r in rows)
    (out / "LANE_BENCH.md").write_text("\n".join(md) + "\n"); (out / "LANE_BENCH.tsv").write_text(tsv)
    return out / "LANE_BENCH.md", out / "LANE_BENCH.tsv"


def study_write(telemetry, out, days=7):
    """out/TOKEN_STUDY.md: the `swarm study` text (per-day token study, north star, rework) from the same telemetry; no model calls."""
    from . import reports
    out = pathlib.Path(out); out.mkdir(parents=True, exist_ok=True)
    lines = [*reports.study_lines(None, days, tele=telemetry), *reports.north_star_lines(days=days, tele=telemetry), reports.rework_line(days, tele=telemetry)]
    p = out / "TOKEN_STUDY.md"; p.write_text("\n".join(["# Token study (daily, windowed)", "", *lines]) + "\n")
    return p
