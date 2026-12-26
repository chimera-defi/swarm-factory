"""The weekly 'is the swarm getting better' read behind one pulse line."""
from __future__ import annotations
import datetime as dt

UTC = dt.timezone.utc
iso = lambda value: value.strftime("%Y-%m-%dT%H:%MZ")


def _pt(value):
    return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)


def weekly_trend(con, now):
    """This 7 d against the previous 7 d, telemetry only: jobs ok per hour, queue depth, idle slot-minutes, failures by cause."""
    def win(lo, hi):
        hrs = (hi - lo).total_seconds() / 3600
        n, ok = con.execute("SELECT count(*), coalesce(sum(ok),0) FROM jobs WHERE ended>=? AND ended<?", (iso(lo), iso(hi))).fetchone() or (0, 0)
        q = con.execute("SELECT ts, sum(queued_for_lane) FROM lane_obs WHERE ts>=? AND ts<? GROUP BY ts", (iso(lo), iso(hi))).fetchall()
        depth = sum(v for _, v in q) / len(q) if q else None
        rows = con.execute("SELECT ts, lane, running, cap FROM lane_obs WHERE ts>=? AND ts<? ORDER BY lane, ts", (iso(lo), iso(hi))).fetchall()
        lanes = {}
        for ts, lane, run, cap in rows: lanes.setdefault(lane, []).append((_pt(ts), run, cap))
        idle = 0.0
        for lane, rs in lanes.items():
            for i, (t, run, cap) in enumerate(rs):
                nxt = rs[i + 1][0] if i + 1 < len(rs) else hi
                idle += max(0, (cap or 0) - run) * max(0.0, (nxt - t).total_seconds() / 60)
        fails = dict(con.execute("SELECT cause, count(*) FROM failures WHERE ts>=? AND ts<? GROUP BY cause", (iso(lo), iso(hi))).fetchall())
        return dict(okh=ok / hrs if hrs else None, jobs=n, depth=depth, idle=idle, fails=fails)
    prev = win(now - dt.timedelta(days=14), now - dt.timedelta(days=7)); week = win(now - dt.timedelta(days=7), now)
    return dict(prev=prev, week=week)


def weekly_line(w):
    """One line: the four weekly numbers, this week after the previous week."""
    p, k = w["prev"], w["week"]
    cell = lambda a, b, d=1: "-" if a is None or b is None else f"{a:.{d}f}->{b:.{d}f}"
    causes = sorted(set(p["fails"]) | set(k["fails"]), key=lambda c: -(k["fails"].get(c, 0) or 0))
    fl = ", ".join(f"{c} {p['fails'].get(c, 0)}->{k['fails'].get(c, 0)}" for c in causes) or "none"
    return f"-- weekly better? (7d vs prev 7d) -- ok/h {cell(p['okh'], k['okh'], 2)} | queue depth {cell(p['depth'], k['depth'])} | idle slot-min {cell(p['idle'], k['idle'])} | failures by cause: {fl}"
