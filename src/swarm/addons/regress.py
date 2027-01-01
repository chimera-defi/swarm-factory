"""Regression alarms: swarm numbers vs their own 7-day baseline, caught within hours, told to the owner.

ALERT ONLY: this module never gates, pauses or changes a setting. One hourly row per metric
appends to REGRESS.tsv in the swarm root; the compare pass flags last hour (two bad samples in
a row) and last 24h against the median of the previous 7 days. A metric with no data says so.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import statistics
import subprocess

from swarm.core import config as _config
from swarm.core.paths import ROOT as _DEFROOT

UTC = dt.timezone.utc

# per metric: direction (less = a drop is bad, more = a rise is bad), relative threshold,
# absolute floor in value units so noise does not alert. train_pass also alerts on its budget.
METRICS = [
    {"name": "land6h_pct", "dir": "less", "rel": 0.25, "floor": 10.0},
    {"name": "train_pass_s", "dir": "more", "rel": 0.5, "floor": 600.0, "budget": True},
    {"name": "held_lanes_n", "dir": "more", "rel": 0.5, "floor": 2.0},
    {"name": "slots_fill_pct", "dir": "less", "rel": 0.3, "floor": 10.0},
    {"name": "fill_yield_n", "dir": "less", "rel": 0.6, "floor": 4.0},
    {"name": "work_gb", "dir": "more", "rel": 0.3, "floor": 5.0},
    {"name": "nonok_share", "dir": "more", "rel": 0.5, "floor": 0.15},
]
HOUR = 3600
DAY = 86400


def iso(ts):
    return dt.datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%MZ")


def bucket(ts):
    return int(ts // HOUR) * HOUR


def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def rows_file(root):
    return pathlib.Path(root) / "REGRESS.tsv"


def read_rows(root):
    """[(bucket_ts, metric, value)] from REGRESS.tsv; non-numeric lines are skipped."""
    out = []
    try:
        lines = rows_file(root).read_text(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        f = line.split("\t")
        if len(f) < 3:
            continue
        try:
            out.append((int(f[0]), f[1], float(f[2])))
        except ValueError:
            continue
    return out


def write_rows(root, rows):
    tmp = rows_file(root).with_suffix(".tmp")
    tmp.write_text("".join(f"{b}\t{m}\t{v}\n" for b, m, v in rows))
    os.replace(tmp, rows_file(root))


# ---------------------------------------------------------------- live measurement

def _tele():
    from swarm.core import telemetry
    return telemetry


def _pulse():
    from swarm.addons import pulse
    return pulse


def land6h(root, lo, hi):
    """Share (%) of merges recorded within 6h of the job's end, from the pulse's own landing_times."""
    try:
        con = _tele().open_ro(root=root)
    except Exception:
        return None
    try:
        mid = dt.datetime.fromtimestamp((lo + hi) / 2, UTC)
        got = _pulse().landing_times(con, mid, iso(lo), name=pathlib.Path(root).name, until=iso(hi))[0]
    except Exception:
        return None
    finally:
        con.close()
    return got


def _log_time(mo, d, h, mi, end):
    """Epoch of a year-less log stamp: the latest such date before end (December lines stay in the old year in January)."""
    year = dt.datetime.fromtimestamp(end, UTC).year
    when = dt.datetime(year, mo, d, h, mi, tzinfo=UTC).timestamp()
    return when if when < end else dt.datetime(year - 1, mo, d, h, mi, tzinfo=UTC).timestamp()


def train_pass(root, lo, hi):
    """Seconds of the landing pass that ended in [lo, hi): max per pass, from OPS_LOOP.log."""
    best = None
    try:
        lines = (pathlib.Path(root) / "OPS_LOOP.log").read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        m = re.match(r"(\d\d)-(\d\d) (\d\d):(\d\d)Z\ttrain\ttook ([\d.]+)s", line)
        if not m:
            continue
        mo, d, h, mi = int(m[1]), int(m[2]), int(m[3]), int(m[4])
        try:
            when = _log_time(mo, d, h, mi, hi)
        except ValueError:
            continue
        if lo <= when < hi:
            v = float(m[5])
            best = v if best is None or v > best else best
    return best


def held_lanes(root, now, conf=None):
    """Lanes held past now while briefs wait in the queue."""
    conf = conf if conf is not None else _config.load()
    holds = {}
    try:
        holds = json.loads((pathlib.Path(root) / "pauses.json").read_text(errors="replace")).get("holds", {}) or {}
    except (OSError, ValueError):
        holds = {}
    waiting = bool(list((pathlib.Path(root) / "queue").glob("*.md")))
    if not waiting:
        return 0
    n = 0
    for lane, L in (conf.get("lanes") or {}).items():
        if _config.lane_held(holds, lane, L, now):
            n += 1
    return n


def slots_fill(root, now, conf=None):
    """Slots in use (%) over minutes of the last hour in which work waited; None when nothing waited."""
    conf = conf if conf is not None else _config.load()
    try:
        con = _tele().open_ro(root=root)
    except Exception:
        return None
    try:
        s = _pulse().slot_stats(con, pathlib.Path(root), conf, dt.datetime.fromtimestamp(now, UTC))
    except Exception:
        return None
    finally:
        con.close()
    total = s.get("total") or 0
    avg, n = s.get("h1") or (None, 0)
    if not n or avg is None or not total:
        return None
    return 100.0 * avg / total


DUTY_RE = {
    "refill": re.compile(r"rows (\d+):"),
    "supply": re.compile(r"queued (\d+):"),
    "standing_fill": re.compile(r"queued (\d+);"),
    "backfill": re.compile(r"drafts queued (\d+)"),
}


def fill_yield(root, lo, hi):
    """Jobs added by refill/supply/standing_fill/backfill in [lo, hi), from OPS_LOOP.log receipts."""
    total = 0
    seen = False
    try:
        lines = (pathlib.Path(root) / "OPS_LOOP.log").read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        m = re.match(r"(\d\d)-(\d\d) (\d\d):(\d\d)Z\t(\w+)\t(.*)", line)
        if not m:
            continue
        mo, d, h, mi, duty = int(m[1]), int(m[2]), int(m[3]), int(m[4]), m[5]
        rx = DUTY_RE.get(duty)
        if not rx:
            continue
        try:
            when = _log_time(mo, d, h, mi, hi)
        except ValueError:
            continue
        if not (lo <= when < hi):
            continue
        seen = True
        mm = rx.search(m[6])
        if mm:
            total += int(mm[1])
    return total if seen else None  # no duty receipts in the window: absent, not zero yield


def work_gb(root):
    """GB under root/work, measured cheaply: one du, never per tick."""
    p = pathlib.Path(root) / "work"
    if not p.exists():
        return None
    try:
        out = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True, timeout=120).stdout.split()
        return int(out[0]) * 1024 / 1e9 if out else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def nonok_share(root, lo, hi):
    """Share of finished jobs (outcome recorded) that did not end ok in [lo, hi)."""
    try:
        con = _tele().open_ro(root=root)
    except Exception:
        return None
    try:
        sx = _tele().success_sql()
        rows = con.execute(f"SELECT {sx} FROM jobs WHERE ended>=? AND ended<? AND {sx} IS NOT NULL", (iso(lo), iso(hi))).fetchall()
    except Exception:
        return None
    finally:
        con.close()
    if not rows:
        return None
    ok = sum(1 for r in rows if r[0])
    return 1.0 - ok / len(rows)


def measure(root, now, m):
    """The metric's value for the last complete hour."""
    lo, hi = bucket(now) - HOUR, bucket(now)
    name = m["name"]
    if name == "land6h_pct":
        return land6h(root, lo, hi)
    if name == "train_pass_s":
        return train_pass(root, lo, hi)
    if name == "held_lanes_n":
        return held_lanes(root, now)
    if name == "slots_fill_pct":
        return slots_fill(root, now)
    if name == "fill_yield_n":
        return fill_yield(root, lo, hi)
    if name == "work_gb":
        return work_gb(root)
    if name == "nonok_share":
        return nonok_share(root, lo, hi)
    return None


# ---------------------------------------------------------------- compare

def verdict(m, v, base):
    """True when v is a bad sample against baseline base (None: no baseline -> no verdict)."""
    if v is None or base is None:
        return False
    rel, floor = m["rel"], m["floor"]
    if m["dir"] == "less":
        return v < base * (1 - rel) and base - v >= floor
    return v > base * (1 + rel) and v - base >= floor


def pass_budget(root=None, conf=None):
    """landing.pass_budget_s in seconds; 600 when unset or unreadable."""
    try:
        conf = conf if conf is not None else _config.load()
        return float((conf.get("landing") or {}).get("pass_budget_s", 600))
    except Exception:
        return 600.0


def budget_over(m, v, root, conf=None):
    if not m.get("budget") or v is None:
        return False
    return v > pass_budget(root, conf)


def alert_reason(rec, root=None):
    """The real reason a flagged metric alerts: over budget N s (value, budget), else the baseline value."""
    if rec.get("over_budget"):
        v = rec.get("now")
        v = float(v) if isinstance(v, (int, float)) else 0.0
        bud = pass_budget(root)
        return f"over budget {max(0.0, v - bud):.0f} s (value {v:g}, budget {bud:g})"
    base = rec.get("base_24h") if rec.get("bad_24h") else rec.get("base_last_hour")
    return f"baseline {base}" if base is not None else "flagged"


def stored_values(rows, now):
    """The stored row for the latest complete hour bucket, by metric (no live measurement)."""
    last_b = bucket(now) - HOUR
    return {mn: val for b, mn, val in rows if b == last_b}


def compare(root, now, rows=None, values=None):
    """{metric: rec} for the CLI and the duty: last hour (two bad samples in a row) and last 24h,
    each against the median of the previous 7 days; missing data is reported, never ok or a drop.
    `values` (stored_values) reads the stored latest hour instead of measuring it again."""
    rows = read_rows(root) if rows is None else rows
    last_b = bucket(now) - HOUR
    prev_b = last_b - HOUR
    start24 = last_b - 23 * HOUR   # first of the 24 closed buckets ending at last_b
    out = {}
    for m in METRICS:
        name = m["name"]
        v = values.get(name) if values is not None else measure(root, now, m)
        prev = next((val for b, mn, val in reversed(rows) if mn == name and b == prev_b), None)
        # last hour: baseline = median of hourly rows of the 7 days before the latest hour
        base1 = median([val for b, mn, val in rows if mn == name and last_b - 7 * DAY <= b < last_b])
        # last 24h: baseline = median of hourly rows of the 7 days before that window
        base24w = median([val for b, mn, val in rows if mn == name and start24 - 7 * DAY <= b < start24])
        # each closed bucket once: the stored 23 buckets, then the latest hour's value (never twice)
        win24 = [val for b, mn, val in rows if mn == name and start24 <= b < last_b] + ([v] if v is not None else [])
        agg24 = median(win24)
        over = budget_over(m, v, root)
        bad_now = verdict(m, v, base1) or over
        bad_prev = verdict(m, prev, base1) if prev is not None else None
        bad_last = bool(bad_now and bad_prev)
        bad24 = bool(verdict(m, agg24, base24w) if agg24 is not None else False) or over
        rec = dict(now=v, prev_hour=prev, base_last_hour=base1, base_24h=base24w, agg24=agg24,
                   missing=v is None, over_budget=over, bad_last_hour=bad_last, bad_24h=bad24,
                   flagged=over or bad_last or bad24, prev_bad=bad_prev)
        out[name] = rec
    return out


# ---------------------------------------------------------------- rows, alerts, duty

def backfill(root, now, days=7, dry=False, rows=None):
    """Fill missing hourly buckets of the last `days` from logs/telemetry so day one has a baseline.
    A dry run keeps the rows in memory only: no REGRESS.tsv is written."""
    rows = read_rows(root) if rows is None else rows
    have = {(b, m) for b, m, _v in rows}
    added = []
    for i in range(1, days * 24 + 1):
        b = bucket(now) - i * HOUR
        if b + HOUR > now:
            continue
        for m in METRICS:
            if m["name"] not in ("land6h_pct", "train_pass_s", "fill_yield_n", "nonok_share"):
                continue  # live-state metrics have no history to backfill
            if (b, m["name"]) in have:
                continue
            v = measure_window(root, b, b + HOUR, m["name"], now)
            if v is None:
                continue
            rows.append((b, m["name"], v))
            added.append((b, m["name"], v))
    if added and not dry:
        write_rows(root, rows)
    return added


def measure_window(root, lo, hi, name, now=None):
    """The metric over a closed hour window [lo, hi)."""
    if name == "land6h_pct":
        return land6h(root, lo, hi)
    if name == "train_pass_s":
        return train_pass(root, lo, hi)
    if name == "fill_yield_n":
        return fill_yield(root, lo, hi)
    if name == "nonok_share":
        return nonok_share(root, lo, hi)
    if name == "held_lanes_n":
        return held_lanes(root, hi)
    if name == "slots_fill_pct":
        return slots_fill(root, hi)
    if name == "work_gb":
        return work_gb(root)
    return None


def append_hour(root, now, dry=False, rows=None):
    """One row per metric for the last complete hour bucket, when missing. A dry run adds to the
    in-memory rows only, so the caller can compare what it would have written."""
    rows = read_rows(root) if rows is None else rows
    b = bucket(now) - HOUR
    if b + HOUR > now:
        return []
    have = {(bb, m) for bb, m, _v in rows}
    added = []
    for m in METRICS:
        if (b, m["name"]) in have:
            continue
        v = measure_window(root, b, b + HOUR, m["name"], now)
        if v is None:
            continue
        rows.append((b, m["name"], v))
        added.append((b, m["name"], v))
    if added and not dry:
        write_rows(root, rows)
    return added


def alert_state(root):
    p = pathlib.Path(root) / "REGRESS_ALERTS.json"
    try:
        v = json.loads(p.read_text(errors="replace"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def save_alerts(root, st):
    p = pathlib.Path(root) / "REGRESS_ALERTS.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    os.replace(tmp, p)


QUEUE_IDLE_METRICS = {"held_lanes_n", "slots_fill_pct", "fill_yield_n"}   # the queue condition itself: told once by the queue-low wake, not by regression alarms


def send_alerts(root, now, comp, send=None, dry=False):
    """One message per flagged metric per 24h to the session routing site.regress_to names."""
    session = None
    try:
        session = _config.site("regress_to") or ""
    except Exception:
        session = ""
    st = alert_state(root)
    sent = []
    for m in METRICS:
        rec = comp.get(m["name"]) or {}
        if not rec.get("flagged") or m["name"] in QUEUE_IDLE_METRICS:
            continue
        if now - st.get(m["name"], 0) < 24 * 3600:
            continue  # one message per metric per 24h: a second run stays silent
        text = (f"regress alarm {m['name']}: now {rec.get('now')} window last24h "
                f"(last-hour bad {rec.get('bad_last_hour')}); {alert_reason(rec, root)}")
        if dry:
            sent.append((m["name"], text))
            continue
        ok = True
        if send is not None:
            ok = bool(send(session, text))
        elif session:
            from swarm.core import notify
            from swarm.core.settings import session_cli
            crss = session_cli() or ""
            ok = bool(crss) and bool(notify.crss_send(crss, notify.run_notice, session, text, timeout=20))
        else:
            print(text)  # unset: print only
            ok = True
        if ok:
            st[m["name"]] = now
            sent.append((m["name"], text))
    if sent and not dry:
        save_alerts(root, st)
    return sent


def flagged_lines(root=None, now=None, only_flagged=False):
    """The flagged metric lines for the condensed status view (addons/top); reads stored rows only:
    no live measurement, no du, so a status screen costs the same as reading REGRESS.tsv.
    Missing data is reported too unless only_flagged, which hides a block with nothing flagged."""
    root = root or _DEFROOT
    now = now or dt.datetime.now(UTC).timestamp()
    rows = read_rows(root)
    last = max((b for b, _, _ in rows), default=None)
    if last is not None and bucket(now) - 6 * HOUR <= last < bucket(now) - HOUR:
        now = last + HOUR   # the ops pass is late: show the newest stored hour, not a blank view
    comp = compare(root, now, rows=rows, values=stored_values(rows, now))
    out = []
    for m in METRICS:
        rec = comp[m["name"]]
        if (rec.get("flagged") or (rec.get("missing") and not only_flagged)):
            head = "MISSING DATA" if rec.get("missing") else "flagged"
            reason = f"baseline {rec.get('base_24h')}" if rec.get("missing") else alert_reason(rec, root)
            out.append(f"regress {m['name']}: {head} now {rec.get('now')} {reason}")
    return out


def run(root=None, now=None, dry=False, send=None):
    """The ops duty: append the hour's rows, compare, alert. ALERT ONLY: nothing is gated or changed.
    A dry run writes no rows and no state file."""
    root = root or _DEFROOT
    root = pathlib.Path(root)
    now = now or dt.datetime.now(UTC).timestamp()
    rows = read_rows(root)
    if not rows:
        backfill(root, now, dry=dry, rows=rows)
    added = append_hour(root, now, dry=dry, rows=rows)
    comp = compare(root, now, rows=rows, values=stored_values(rows, now))
    sent = send_alerts(root, now, comp, send=send, dry=dry)
    n_flag = sum(1 for r in comp.values() if r.get("flagged"))
    return f"regress rows {len(added)} flagged {n_flag} sent {len(sent)}"
