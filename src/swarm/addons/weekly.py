"""The weekly 'is the swarm getting better' read behind the pulse lines, and the per-day readback under it."""
from __future__ import annotations
import datetime as dt
import sqlite3

from .daily import daily_lines, daily_rows

UTC = dt.timezone.utc
iso = lambda value: value.strftime("%Y-%m-%dT%H:%MZ")


def _pt(value):
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)


def _claude_tok_per_branch(con, lo, hi):
    """Claude tokens spent per branch landed in the window (lands rows that count, outcome NULL); (None, None) without the columns."""
    try:
        tok = con.execute("SELECT coalesce(sum(x.tok),0) FROM (SELECT coalesce(j.tok_in_fresh,0)+coalesce(j.tok_cache_read,0)+coalesce(j.tok_cache_write,0)+coalesce(j.tok_output,0) tok FROM jobs j JOIN lands l ON l.job_row_id=j.id WHERE l.outcome IS NULL AND l.ts>=? AND l.ts<? AND (j.provider_key='anthropic api' OR j.lane LIKE 'api%' OR j.model LIKE 'claude-%')) x", (iso(lo), iso(hi))).fetchone()[0] or 0
        br = con.execute("SELECT count(DISTINCT branch) FROM lands WHERE outcome IS NULL AND ts>=? AND ts<?", (iso(lo), iso(hi))).fetchone()[0] or 0
    except sqlite3.Error: return None, None
    return (tok / br) if br else None, br


def _failure_causes(con, lo, hi):
    """Failure causes of a window, without the by-design restart stops (ASKS 916): the graceful restart/deploy drain receipts."""
    try:
        rows = con.execute("SELECT cause, blame, count(*) FROM failures WHERE ts>=? AND ts<? GROUP BY cause, blame", (lo, hi)).fetchall()
    except sqlite3.Error:
        rows = [(c, None, n) for c, n in con.execute("SELECT cause, count(*) FROM failures WHERE ts>=? AND ts<? GROUP BY cause", (lo, hi)).fetchall()]
    out = {}
    for c, b, n in rows:
        if c == "restart_stopped" or (c == "stopped_requeued" and b == "restart"): continue   # by design, not a failure
        out[c] = out.get(c, 0) + n
    return out


def weekly_trend(con, now, root=None):
    """This 7 d against the previous 7 d, telemetry only: jobs ok per hour, queue depth, idle slot-minutes, failures by cause; days: the per-day readback when root is given."""
    def first(table, col):
        r = con.execute(f"SELECT min({col}) FROM {table}").fetchone()
        return _pt(r[0]) if r and r[0] else None
    job_first, fail_first = first("jobs", "ended"), first("failures", "ts")
    def win(lo, hi):
        hrs = (hi - lo).total_seconds() / 3600
        n, ok = con.execute("SELECT count(*), coalesce(sum(ok),0) FROM jobs WHERE ended>=? AND ended<?", (iso(lo), iso(hi))).fetchone() or (0, 0)
        q = con.execute("SELECT ts, max(queue_total) FROM lane_obs WHERE ts>=? AND ts<? GROUP BY ts HAVING max(queue_total) IS NOT NULL", (iso(lo), iso(hi))).fetchall()
        depth = sum(v for _, v in q) / len(q) if q else None
        rows = con.execute("SELECT ts, lane, running, cap FROM lane_obs WHERE ts>=? AND ts<? ORDER BY ts", (iso(lo), iso(hi))).fetchall()
        times = sorted({_pt(ts) for ts, *_ in rows})
        gaps = sorted((b - a).total_seconds() for a, b in zip(times, times[1:]) if b > a)
        step = dt.timedelta(seconds=gaps[len(gaps) // 2]) if gaps else None
        lanes = {}
        for ts, lane, run, cap in rows: lanes.setdefault(lane, []).append((_pt(ts), run, cap))
        idle = None if not rows else 0.0
        if rows:
            for lane, rs in lanes.items():
                for t, run, cap in rs:
                    nxt = next((u for u in times if u > t), None)
                    if nxt is None:
                        if step is None: continue
                        nxt = min(hi, t + step)
                    nxt = min(nxt, hi)
                    idle += max(0, (cap or 0) - run) * max(0.0, (nxt - t).total_seconds() / 60)
        okh = ok / hrs if hrs and job_first and job_first <= lo else None
        fails = None if not (fail_first and fail_first <= lo) else _failure_causes(con, iso(lo), iso(hi))
        sg = eg = fr = None
        if rows:
            sg = (_pt(rows[0][0]) - lo).total_seconds() / 86400
            eg = (hi - _pt(rows[-1][0])).total_seconds() / 86400
            fr = (_pt(rows[-1][0]) - _pt(rows[0][0])).total_seconds() / (hi - lo).total_seconds()
        ctb, _br = _claude_tok_per_branch(con, lo, hi)
        return dict(okh=okh, jobs=n, depth=depth, idle=idle, fails=fails, sg=sg, eg=eg, fr=fr, has=bool(rows), ctb=ctb)
    prev = win(now - dt.timedelta(days=14), now - dt.timedelta(days=7)); week = win(now - dt.timedelta(days=7), now)
    if prev["has"] and week["has"] and (prev["sg"] > week["sg"] + 1e-9 or prev["eg"] > week["eg"] + 1e-9 or prev["fr"] < week["fr"] - 1e-9):
        prev["depth"] = prev["idle"] = None
    return dict(prev=prev, week=week, days=daily_rows(con, root, now) if root is not None else [])


def weekly_line(w):
    """One line: the four weekly numbers, this week after the previous week."""
    p, k = w["prev"], w["week"]
    cell = lambda a, b, d=1: "-" if b is None else f"{'?' if a is None else f'{a:.{d}f}'}->{b:.{d}f}"
    causes = sorted(set(p["fails"] or {}) | set(k["fails"] or {}), key=lambda c: -((k["fails"] or {}).get(c, 0) or 0))
    fl = "-" if k["fails"] is None else (", ".join(f"{c} {'?' if p['fails'] is None else p['fails'].get(c, 0)}->{k['fails'].get(c, 0)}" for c in causes) or ("none" if p["fails"] is not None else "?->none"))
    cellk = lambda a, b: "-" if b is None else f"{'?' if a is None else f'{a/1000:.0f}k'}->{b/1000:.0f}k"
    return f"-- weekly better? (7d vs prev 7d) -- ok/h {cell(p['okh'], k['okh'], 2)} | queue depth {cell(p['depth'], k['depth'])} | idle slot-min {cell(p['idle'], k['idle'])} | claude tok per landed branch {cellk(p['ctb'], k['ctb'])} | failures by cause: {fl}"


def weekly_lines(w):
    """The weekly line, then one line per day for the last 7 days and the plain-words line when it applies."""
    return [weekly_line(w)] + daily_lines(w.get("days") or [])
