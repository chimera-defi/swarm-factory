"""Agent37 busy-vs-billed time: box create/delete events, recorded box jobs and daily spend; read-only, caller names via `_T`."""
import datetime as dt, json, pathlib, re, sqlite3

from swarm.core import tools

_T = None   # telemetry.py's globals, set once when it loads

def _a37_ts(text):
    if not text: return None
    try: return dt.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00")).astimezone(dt.timezone.utc)
    except (ValueError, TypeError): return None

def _a37_events(root):
    """(coverage start, [(ts, event, box id)]) from A37_BOXES.tsv; coverage is the first explicit coverage marker, else None."""
    try: lines = (root / "A37_BOXES.tsv").read_text().splitlines()
    except OSError: return None, []
    cov, evs = None, []
    for line in lines:
        c = line.split("\t")
        if len(c) < 3: continue
        ts = _a37_ts(c[0]); kind, did = c[1].strip(), c[2].strip()
        if ts is None: continue
        if kind == "coverage": cov = ts if cov is None or ts < cov else cov
        elif kind in ("create", "delete"): evs.append((ts, kind, did))
    return cov, sorted(evs)

def _a37_box_intervals(root, events, now):
    """[(box id, created, deleted-or-None)] paired create/delete events; an open box is closed at now only when it is still in .a37_boxes.json."""
    try: live = set(json.loads((root / ".a37_boxes.json").read_text()).keys())
    except (OSError, ValueError, TypeError, AttributeError): live = set()
    active, done = {}, []
    for ts, kind, did in events:
        if kind == "create": active.setdefault(did, ts)
        elif kind == "delete" and did in active: done.append((did, active.pop(did), ts))
    done.extend((did, born, now if did in live else None) for did, born in active.items())
    return done

def _a37_busy_jobs(root):
    """[(started, ended)] for recorded jobs that ran on a box, or None when the db is absent/unreadable."""
    p = _T["db_path"](root)
    if not p.exists(): return None
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try: rows = con.execute("SELECT started, ended, dur_s FROM jobs WHERE where_run='box'").fetchall()
        finally: con.close()
    except sqlite3.Error:
        return None
    out = []
    for st_s, en_s, dur in rows:
        st, en = _a37_ts(st_s), _a37_ts(en_s)
        if en is None and st is None: continue
        if st is None and en is not None and dur is not None:
            try: st = en - dt.timedelta(seconds=float(dur))
            except (TypeError, ValueError): pass
        out.append((st, en))
    return out

def _a37_spend_days(root):
    """{date: usd} from provider_costs.tsv agent37_day rows (costbench reads Agent37 /v1/usage daily); {} when absent."""
    try: lines = (root / "provider_costs.tsv").read_text().splitlines()
    except OSError: return {}
    out = {}
    for line in lines:
        c = line.split("\t")
        if len(c) >= 4 and c[1] == "agent37_day":
            try: out[c[2]] = float(c[3])
            except ValueError: pass
    return out

def _a37_overlap(a, b, lo, hi):
    """Seconds of [a, b) inside [lo, hi); a or b None means unbounded on that side."""
    lo2 = lo if a is None else max(a, lo)
    hi2 = hi if b is None else min(b, hi)
    return max(0.0, (hi2 - lo2).total_seconds())

def box_fill(con, now):
    """Box provider and box id from STATUS 'sandbox <provider> <box id>' rows, NULL-only, onto the job row (same job and lane) that ended nearest the row, within 30 min."""
    cand = {}
    for rid, job, lane, ended in con.execute("SELECT id, job, lane, ended FROM jobs WHERE box_provider IS NULL AND ended IS NOT NULL").fetchall():
        if (t := _a37_ts(ended)) is not None: cand.setdefault((job, lane), []).append((rid, t.timestamp()))
    n, used = 0, set()
    events = list(_T["status_events"](now, 24 * 400))
    for ts, lane, job, ev, det, dur in events:
        if ev != "sandbox": continue
        prov, bid = ("devin", det) if det.startswith("devin-") else (det, dur)
        if prov not in ("agent37", "ssh", "devin"): continue
        best = min(((abs(t - ts.timestamp()), rid) for rid, t in cand.get((job, lane), []) if rid not in used), default=None)
        if best and best[0] <= 1800:
            used.add(best[1]); n += con.execute("UPDATE jobs SET box_provider=?, box_id=? WHERE id=? AND box_provider IS NULL", (prov, bid, best[1])).rowcount
    for ts, lane, job, ev, det, dur in events:   # a stopped box job never reached its closing sandbox row: take the provider from its restart row
        if ev != "stopped": continue
        m, mp = re.search(r"\bbox=(\S+)", dur or ""), re.search(r"\bprovider=([\w-]+)", dur or "")
        if not m or not mp: continue
        best = min(((abs(t - ts.timestamp()), rid) for rid, t in cand.get((job, lane), []) if rid not in used), default=None)
        if best and best[0] <= 1800:
            used.add(best[1]); n += con.execute("UPDATE jobs SET box_provider=?, box_id=? WHERE id=? AND box_provider IS NULL", (mp.group(1), m.group(1), best[1])).rowcount
    return n

def hamster_fill(con):
    """NULL-only: a tool without a checkout may run on its own service (Tool.own_boxes), not in a sandbox box: name that provider where no sandbox row did."""
    lanes = {r[0] for r in con.execute("SELECT DISTINCT lane FROM jobs WHERE box_provider IS NULL").fetchall()}
    n = 0
    for lane in lanes:
        tool = con.execute("SELECT tool FROM lane_hist WHERE lane=? ORDER BY ts DESC LIMIT 1", (lane,)).fetchone()
        kind = tools.of(tool[0] if tool else str(lane).split("-")[0])
        if not kind.checkout and (own := kind.own_boxes({})):
            n += con.execute("UPDATE jobs SET box_provider=?, box_id=? WHERE lane=? AND box_provider IS NULL", (own, own, lane)).rowcount
    return n

def a37_busy_billed_rows(root=None, now=None):
    """One dict per UTC day: day, boxes, billed_box_hours, busy_box_hours, busy_pct, spend_usd, usd_per_busy_hour.
    Unknown strings ('unknown') wherever the recorded data cannot give the value; no silent estimates."""
    root = pathlib.Path(root or _T["ROOT"]); now = now or dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None: now = now.replace(tzinfo=dt.timezone.utc)
    now = now.astimezone(dt.timezone.utc)
    cov, events = _a37_events(root)
    intervals = _a37_box_intervals(root, events, now) if cov is not None else []
    budget_jobs = _a37_busy_jobs(root)
    spend_days = _a37_spend_days(root)
    busy_days = {x.date() for pair in (budget_jobs or []) for x in pair if x is not None}
    ts_all = [now, *(ts for ts, _, _ in events), *(x for _, a, b in intervals for x in (a, b))] + ([cov] if cov is not None else [])
    days = {x.date() for x in ts_all if x is not None} | busy_days
    for d in spend_days:
        try: days.add(dt.date.fromisoformat(d))
        except ValueError: pass
    first_busy_day = min(busy_days, default=None)
    rows, one = [], dt.timedelta(days=1)
    for day in sorted(days):
        lo = dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc); hi = lo + one
        if cov is None or lo < cov or any(b is None and a < hi for _did, a, b in intervals):
            boxes = billed = "unknown"
        else:
            ovs = [(did, ov) for did, a, b in intervals if (ov := _a37_overlap(a, b, lo, hi)) > 0]
            boxes, billed = str(len({did for did, _ in ovs})), f"{sum(ov for _, ov in ovs) / 3600:.2f}"
        if not budget_jobs or (first_busy_day is not None and day < first_busy_day) or any(en is not None and st is None and lo <= en < hi for st, en in budget_jobs):
            busy = "unknown"
        else:
            busy = f"{sum(_a37_overlap(st, en, lo, hi) for st, en in budget_jobs if en is not None) / 3600:.2f}"
        d_iso = day.isoformat()
        spend = f"{spend_days[d_iso]:.4f}" if d_iso in spend_days else "unknown"
        pct = f"{100.0 * float(busy) / float(billed):.1f}" if billed != "unknown" and busy != "unknown" and float(billed) > 0 else "unknown"
        usd_busy = f"{float(spend) / float(busy):.4f}" if spend != "unknown" and busy != "unknown" and float(busy) > 0 else "unknown"
        rows.append(dict(day=d_iso, boxes=boxes, billed_box_hours=billed, busy_box_hours=busy,
                         busy_pct=pct, spend_usd=spend, usd_per_busy_hour=usd_busy))
    return rows

def a37_busy_billed(now=None):
    """Write reports/A37_BUSY_BILLED.tsv from recorded Event/Telemetry data; returns the receipt line."""
    root = pathlib.Path(_T["ROOT"])
    if not ((root / ".a37_boxes.json").exists() or _a37_events(root)[1]): return ""   # no such boxes here
    rows = a37_busy_billed_rows(root, now)
    path = pathlib.Path(_T["ROOT"]) / "reports" / "A37_BUSY_BILLED.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ("day", "boxes", "billed_box_hours", "busy_box_hours", "busy_pct", "spend_usd", "usd_per_busy_hour")
    text = "\t".join(cols) + "\n" + "".join("\t".join(str(r[c]) for c in cols) + "\n" for r in rows)
    tmp = path.with_name(path.name + ".tmp"); tmp.write_text(text); tmp.replace(path)
    return f"agent37 busy/billed: {len(rows)} day(s) -> reports/A37_BUSY_BILLED.tsv"
