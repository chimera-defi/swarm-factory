from __future__ import annotations
import logging

import collections
import contextlib
import datetime as dt
import json
import math
import os
import pathlib
import re
import sqlite3
import statistics
import sys
from typing import Any

from swarm.addons import rework as _rework
from swarm.core import paths as _paths, settings, telemetry_views as _tv

PULSE: dict = {}   # what this package may not import; swarm.cli fills it
UTC = dt.timezone.utc
ISO_MINUTE = "%Y-%m-%dT%H:%MZ"
PLAN_PERIOD_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_MONTHS = {m: i for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}
_MISSING = object()


def _connect(db_path: Any) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


connect_ro = _connect


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try: return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error: return set()


columns = _columns


def rows(conn: sqlite3.Connection, sql: str, args: tuple = (), default: Any = _MISSING) -> list:
    """fetchall; a passed default is the report's answer on an older schema."""
    try: return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        if default is _MISSING: raise
        return default


def row(conn: sqlite3.Connection, sql: str, args: tuple = (), default: Any = _MISSING) -> Any:
    try: return conn.execute(sql, args).fetchone()
    except sqlite3.Error:
        if default is _MISSING: raise
        return default


def scalar(conn: sqlite3.Connection, sql: str, args: tuple = (), default: Any = None) -> Any:
    try: got = conn.execute(sql, args).fetchone()
    except sqlite3.Error: return default
    return got[0] if got else default


def dict_rows(conn: sqlite3.Connection, sql: str, args: tuple = (), default: Any = _MISSING) -> list[dict]:
    try: cur = conn.execute(sql, args)
    except sqlite3.Error:
        if default is _MISSING: raise
        return default
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _merge(dst, src):
    for k, v in src.items():
        b = dst[k]
        for f in ("tin", "tout", "cr", "cw", "cost", "n"): b[f] += v[f]


def md_row(cells): return "| " + " | ".join(map(str, cells)) + " |"


def md_table(headers, rows, aligns=None):
    sep = aligns if isinstance(aligns, str) else "|".join(aligns or ["---"] * len(headers))
    return ["| " + " | ".join(headers) + " |", "|" + sep + "|", *rows]


def tsv(cols, rows):
    return "\n".join(["\t".join(cols), *("\t".join(map(str, r)) for r in rows)]) + "\n"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def as_utcnow(value: Any = None) -> dt.datetime:
    """now, or a datetime/epoch normalized to aware UTC."""
    if value is None: return _now()
    if isinstance(value, (int, float)): return dt.datetime.fromtimestamp(value, dt.timezone.utc)
    return value.astimezone(dt.timezone.utc) if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _parse_ts(value: Any) -> dt.datetime | None:
    if value is None or value == "": return None
    text = str(value).strip()
    if text.endswith("Z"): text = text[:-1] + "+00:00"
    try: parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        try: return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
        except (TypeError, ValueError, OSError): return None
    if parsed.tzinfo is None: parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


parse_ts = _parse_ts
iso_minute = lambda value: value.strftime(ISO_MINUTE)


def parse_day(text: Any, now: dt.datetime) -> dt.datetime | None:
    """UTC date from a report cell ('Jan 16, 2027', 'Jan 20', or an ISO date), else None."""
    now = as_utcnow(now)
    try:
        if m := re.search(r"(\d{4})-(\d{2})-(\d{2})", text or ""):
            return dt.datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=dt.timezone.utc)
        if m := re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})(?:,\s*(\d{4}))?", text or "", re.I):
            d = dt.datetime(int(m[3]) if m[3] else now.year, _MONTHS[m[1].title()], int(m[2]), tzinfo=dt.timezone.utc)
            return d.replace(year=d.year + 1) if not m[3] and d < now - dt.timedelta(days=20) else d
    except ValueError:
        pass
    return None


def minute_or_day(value: dt.datetime | None) -> str:
    """Report read date: day-only at midnight, minute precision otherwise."""
    return "" if value is None else value.strftime("%Y-%m-%d") if not (value.hour or value.minute or value.second) else iso_minute(value)


def month_day_time(text: str, now: dt.datetime, *, zoned: bool = False, future_slop: dt.timedelta = dt.timedelta(0)) -> dt.datetime:
    """Undated-year 'MM-DD HH:MM[Z]' log stamp; a future stamp belongs to last year."""
    t = dt.datetime.strptime(f"{now.year}-{text}", "%Y-%m-%d %H:%M" + ("Z" if zoned else "")).replace(tzinfo=now.tzinfo or dt.timezone.utc)
    return t.replace(year=now.year - 1) if t > now + future_slop else t


def percentile(values: list[float], q: float, *, high: bool = True) -> Any:
    xs = sorted(values)
    if not xs: return None
    i = math.ceil(q * len(xs)) - 1 if high else max(0, int(q * len(xs)) - 1)
    return xs[min(len(xs) - 1, i)]


def median(values: Any) -> Any:
    xs = [x for x in values if x is not None]
    return statistics.median(xs) if xs else None


def fmt_number(v: Any, nd: int = 2, none: str = "-") -> str:
    return none if v is None else f"{v:.{nd}f}"


def fmt_pct(v: Any, nd: int = 1) -> str:
    return "-" if v is None else f"{v:.{nd}f}%"


def fmt_tokens(n: Any, *, none: str = "-", billion_nd: int = 1, million_nd: int = 1, thousand_nd: int = 1, small_nd: int | None = None) -> str:
    if n is None: return none
    if n >= 1e9: return f"{n / 1e9:.{billion_nd}f}B"
    if n >= 1e6: return f"{n / 1e6:.{million_nd}f}M"
    if n >= 1e3: return f"{n / 1e3:.{thousand_nd}f}k"
    return f"{n:.{small_nd}f}" if small_nd is not None else str(int(n))


def num(value: Any) -> float:
    try: return float(value)
    except (TypeError, ValueError): return 0.0


def plan_cost(usd: Any, period_days: int, used: Any = None, elapsed_days: Any = None) -> tuple[Any, Any, Any]:
    """Plan cost for a period: price x measured quota share, else price x elapsed-days share."""
    if not usd: return None, None, None
    if used is not None: return float(usd) * float(used), float(used), "quota"
    if elapsed_days is not None and period_days:
        share = min(1.0, max(0.0, float(elapsed_days) / period_days))
        return float(usd) * share, share, "days"
    return None, None, None


def job_token_parts(row: dict) -> tuple[Any, Any, Any, bool]:
    """(fresh input, output, cache read, any token field recorded) across old and new job column spellings."""
    cr = row.get("tok_cache_read") if row.get("tok_cache_read") is not None else row.get("tok_cache_combined")
    fresh = row.get("tok_in_fresh")
    if fresh is None:
        fresh = row.get("tokens_in")
        if fresh is not None and row.get("where_run") in ("box", "agent37") and cr:
            fresh = max(0.0, num(fresh) - num(cr))
    out = row.get("tok_output") if row.get("tok_output") is not None else row.get("tokens_out")
    recorded = any(row.get(k) is not None for k in ("tok_in_fresh", "tok_output", "tok_cache_read", "tok_cache_write",
                                                    "tok_cache_combined", "tokens_in", "tokens_out"))
    return fresh, out, cr, recorded


def job_cost_rollup(conn: sqlite3.Connection, lane: str, since: str, *, success_expr: str = "ok", unpriced: bool = False) -> dict:
    """One lane's jobs/success/landed/token/cost rollup since an ISO minute."""
    extra = (""
             if not unpriced else
             ", coalesce(sum(CASE WHEN cost_usd IS NULL OR cost_usd=0 THEN coalesce(tokens_in,0) ELSE 0 END),0) unpriced_in"
             ", coalesce(sum(CASE WHEN cost_usd IS NULL OR cost_usd=0 THEN coalesce(tokens_out,0) ELSE 0 END),0) unpriced_out")
    sql = ("SELECT count(*) jobs, coalesce(sum(CASE WHEN " + success_expr + "=1 THEN 1 ELSE 0 END),0) ok, "
           "coalesce(sum(coalesce(landed,0)),0) landed, coalesce(sum(coalesce(tokens_in,0)+coalesce(tokens_out,0)),0) tokens, "
           "coalesce(sum(cost_usd),0) billed, sum(cost_usd IS NULL) cost_null" + extra + " FROM jobs WHERE lane=? AND ended>=?")
    keys = ("jobs", "ok", "landed", "tokens", "billed", "cost_null") + (("unpriced_in", "unpriced_out") if unpriced else ())
    return dict(zip(keys, conn.execute(sql, (lane, since)).fetchone()))


MIN_JOBS = 30
QWINS = ("5h", "daily", "weekly", "monthly")
KIND_ALIAS = {"5h": "5h", "5-hour": "5h", "daily": "daily", "weekly": "weekly", "monthly": "monthly",
              "month": "monthly", "rolling": "5h", "window5h": "5h", "rolling5h": "5h", "weekly7d": "weekly",
              "pass": "monthly"}
VALUE_COLS = ["week", "lane", "plan_usd", "period", "window", "used_pct", "jobs_since_start", "spend_usd",
              "projected_jobs", "jobs_per_usd", "tokens_per_usd", "cost_per_job", "band", "standard_jobs_per_usd",
              "landed", "cost_usd", "cost_per_ok", "cost_per_landed"]
DAILY_COLS = ["day", "jobs", "briefs_landed", "ok_pct", "fresh_in", "tokens_out", "cache_read",
              "fresh_in_per_job", "out_per_job", "cache_read_per_job", "fresh_in_per_landed",
              "out_per_landed", "cache_read_per_landed", "work_tok_per_landed", "review_tok_per_landed",
              "rebase_tok_per_landed", "total_tok_per_landed", "tokens_recorded_pct", "comparable", "review_pct", "claude_api_usd"]
NORTH_STAR_MIN_COVERAGE = 80.0   # percent of jobs with any token field recorded; below this a day is not comparable
STATE = "provider_verdicts.json"
RULES = """- **TOO-FEW-JOBS**: fewer than 30 jobs in the 7-day window (no verdict yet).
- **DROP**: success% < 70, or median tokens/s < 40% of the median of the other lanes with 30+ jobs.
- **KEEP**: success% >= 90 and median tokens/s >= the peers' median (a healthy flat-plan lane is KEEP without that speed bar).
- **TUNE**: anything else (or no tokens/s to compare).
Flat-plan/subscription lanes are never dropped on cost; cost is information only. success% is the shared definition (build: a commit or named report file; review: a VERDICT line); no-change% is shown separately and leaves out restart kills (the runner's fault, not the lane's); landed% is shown for information only and does not affect the verdict.
- **Fair value** (pulse VALUE block, jobs/$ fair column): projected jobs per full plan period = jobs since the plan cycle start over the quota fraction used in the lane's own window; jobs/$ and tokens/$ divide by the plan price (measured spend per job for pay-as-you-go/credit lanes). The projected figure prints only at 5%+ quota used, else n/a with raw jobs and spend so far. The fair band marks lanes within ±10 points of the median used fraction of the flat-plan lanes; its median jobs/$ is the standard number (VALUE.tsv, one row per lane per week)."""


def flat_lane(L):
    """A lane whose next job costs nothing more: a subscription or a free one."""
    return L.get("billing") in ("plan", "free") or (not L.get("billing") and L.get("paid") is False)


def provider_name(L):
    """The provider's name as a quota report writes it: the lane's provider setting, else its gateway."""
    return (settings.lane(L, "provider") or L.get("gateway") or "").lower()


def plan_renewal(L, now, days):
    """Next renewal of a lane's plan: plan_renews, moved on by whole periods once it has passed; None when unset."""
    d = parse_day(settings.lane(L, "plan_renews"), now)
    while d and d <= now: d += dt.timedelta(days=days)
    return d


def med(xs): return median(xs)
def fmt(v, nd=2): return fmt_number(v, nd)
def pct(v): return fmt_pct(v)


def provider_collect(con, now=None, tele=None, lanes=None):
    """One dict per lane from the 7-day window; tele.agg is the lane_day aggregate, so ok% and land% match the scorecard;
    in the order of lanes (the config's), then by name."""
    lanes = lanes or {}; place = {n: i for i, n in enumerate(lanes)}
    tele = tele or PULSE.get("telemetry")
    now = now or dt.datetime.now(dt.timezone.utc); since = iso_minute(now - dt.timedelta(days=7))
    rows = dict_rows(con, tele.agg(f"ended>='{since}'", "'7d'"))
    extra = {r[0]: r[1:] for r in con.execute(f"SELECT lane, median(CASE WHEN {tele.success_sql()}=1 THEN tps END), sum(landed), sum({_tv.restart_sql()}) FROM jobs WHERE ended>=? GROUP BY lane", (since,))}
    plan = {r[0]: r[1:] for r in con.execute("SELECT lane, plan_usd, plan_period FROM lane_hist h WHERE ts=(SELECT max(ts) FROM lane_hist x WHERE x.lane=h.lane)")}
    conc = {r[0]: r[1:] for r in con.execute("SELECT lane, ok_parallel, onset_parallel FROM lane_conc")}; out = []
    for r in rows:
        lane = r["lane"]; mt, landed, rs = extra.get(lane, (None, 0, 0)); tokens = (r["tokens_in"] or 0) + (r["tokens_out"] or 0); cost = r["cost_usd"]
        usd, period = plan.get(lane, (None, None)); landed = landed or 0; success = r["success"] or 0; free = bool(settings.lane(lanes.get(lane, {}), "free_models"))
        po = None if cost is None else cost / success if success else float("inf") if cost else None
        out.append(dict(lane=lane, jobs=r["jobs"], success=success, success_pct=r["success_pct"], nochange_pct=r["nochange_pct"], nochange=r["nochange"] or 0,
                        ok_pct=r["success_pct"], causes={k: r[k] for k in tele.CAUSES}, plan_per_job=(usd / r["jobs"]) if usd and r["jobs"] and not free else None, free_model=free,
                        restarts=rs or 0, med_tps=mt, tokens=tokens, cost=cost, plan_usd=usd, period=period,
                        cost_per_m=cost * 1e6 / tokens if tokens and cost is not None else None, land_pct=r["land_pct"], landed=landed,
                        cost_per_success=po, cost_per_ok=po, flat_plan=bool(usd), conc=conc.get(lane, (None, None))))
    return sorted(out, key=lambda r: (place.get(r["lane"], len(place)), r["lane"]))


def verdicts(rows):
    """Set r['verdict']; medians are over lanes with MIN_JOBS+ jobs. Returns (tps median, cost/success median).
    DROP only for success% < 70 or median tokens/s < 40% of the other lanes' median (30+ jobs). Cost never drops a
    flat-plan lane; healthy flat-plan lanes are KEEP."""
    big = [r for r in rows if r["jobs"] >= MIN_JOBS]; tm = med(r["med_tps"] for r in big); cm = med(r["cost_per_ok"] for r in big if r["cost_per_ok"] not in (None, float("inf")))
    for r in rows:
        if r["jobs"] < MIN_JOBS: r["verdict"] = "TOO-FEW-JOBS"; continue
        pt = med(x["med_tps"] for x in big if x is not r); pt = pt if pt is not None else tm
        slow = r["med_tps"] is not None and pt is not None and r["med_tps"] < 0.4 * pt
        flat = bool(r.get("flat_plan") or r.get("plan_usd") or r.get("plan_period") or r.get("subscription") or r.get("paid") is False)
        sp = r.get("success_pct", r.get("ok_pct"))
        r["verdict"] = "DROP" if sp < 70 or slow else "KEEP" if sp >= 90 and (flat or (r["med_tps"] is not None and (pt is None or r["med_tps"] >= pt))) else "TUNE"
    return tm, cm


def payg_lanes(lanes):
    """Pay-as-you-go lanes: the config's billing == 'payg' (measured spend, never plan/jobs)."""
    return tuple(sorted(k for k, v in (lanes or {}).items() if v.get("billing") == "payg"))


def clock_on(day, h, m, s):
    try: return day.replace(hour=int(h), minute=int(m), second=int(s or 0))
    except ValueError: return day


def _cell_reset(text, base):
    """UTC datetime from a cell naming a reset date/time, else None."""
    if (d := parse_day(text, base)) is None: return None
    tm = re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*Z\b", text or "")
    return clock_on(d, tm[1], tm[2], tm[3]) if tm else d


def _report_read(first, cell, now, written):
    """Read time: the time in the last column on the date in the report's first line; undated, when the file was written."""
    cell = cell or ""; base = parse_day(first or "", now) or parse_day(cell, now) or written
    if m := re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?", cell):
        return clock_on(base, m[4], m[5], m[6])
    if tm := re.search(r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?\s*Z\b", cell):
        return clock_on(base, tm[1], tm[2], tm[3])
    return base





def _window_cell(text, slot, base):
    """One new-form window cell -> {kind, pct, reset, named, cell}, or None when it holds no reading."""
    t = (text or "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", re.sub(r"\([^)]*\)", "", t).replace("**", ""))
    if not m: return None
    kind = ("daily" if re.search(r"\bdaily\b", t, re.I) else "5h") if slot == "5h_daily" else slot
    rd = _cell_reset(t, base); return {"kind": kind, "pct": float(m[1]), "reset": rd.timestamp() if rd else None, "named": rd is not None, "cell": t}


def cell_windows(text):
    """Per-window used percent from a report Used cell: {'5h': 0.0, 'weekly': 2.0}."""
    out = {}
    for f in re.split(r"[;,]", text or ""):
        k = next((KIND_ALIAS[w] for w in KIND_ALIAS if re.search(rf"\b{w}\b", f, re.I)), None)
        p = re.search(r"(\d+(?:\.\d+)?)\s*%", f)
        if p and k:
            out.setdefault(k, float(p[1]))
    return out


def used_pct_cell(text):
    """Largest percent before 'Mix:' in a report Used cell."""
    nums = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)%", re.sub(r"\([^)]*\)", "", (text or "").split("Mix:")[0]))]
    return max(nums) if nums else None


def quota_report_rows(root, now=None):
    """(file, rows) of the newest reports/QUOTA_CHROME_*.md by mtime; columns read from the header row, old or per-window:
    row has provider, plan, read, read_at, windows {kind: {pct, reset, named}}, plus old used/remaining/resets/url keys."""
    root = pathlib.Path(root); now = as_utcnow(now); fs = _paths.quota_reports(root)
    if not fs: return None, []
    f = max(fs, key=lambda p: (p.stat().st_mtime_ns, p.name)); lines = f.read_text(errors="replace").splitlines()
    first = next((l for l in lines if l.strip()), ""); base = parse_day(first, now) or parse_day(f.name, now) or now
    hdr = next((([x.strip() for x in l.strip("|").split("|")], i) for i, l in enumerate(lines) if l.startswith("|") and l.strip("|").split("|")[0].strip().lower() == "provider"), None)
    if hdr is None: return f, []
    hdr, hpos = hdr; low = [h.lower() for h in hdr]; old = any("remaining" in h or h == "used" for h in low); cols = {}
    if old:
        pats = (("provider", lambda h: "provider" in h), ("plan", lambda h: "plan" in h), ("used", lambda h: h.startswith("used")), ("remaining", lambda h: "remaining" in h),
                ("resets", lambda h: "reset" in h or "renew" in h), ("url", lambda h: "url" in h or "source" in h), ("read", lambda h: "read" in h or "time" in h))
    else:
        pats = (("provider", lambda h: "provider" in h), ("plan", lambda h: "plan" in h or "price" in h), ("5h_daily", lambda h: re.search(r"5[- ]?hour|\b5h\b|\bdaily\b", h)),
                ("weekly", lambda h: "weekly" in h), ("monthly", lambda h: "monthly" in h), ("read", lambda h: "read" in h or "browser" in h or "page" in h))
    for i, h in enumerate(low):
        k = next((n for n, ok in pats if ok(h)), None)
        if k: cols[k] = i
    cell = lambda c, k: c[cols[k]] if k in cols and cols[k] < len(c) else ""
    rows = []
    for l in lines[hpos + 1:]:
        if not l.startswith("|"): continue
        c = [x.strip() for x in l.strip("|").split("|")]; c += [""] * (len(hdr) - len(c))
        if all(not x or set(x) <= set("-: ") for x in c): continue
        rd0 = _report_read(first, cell(c, "read"), now, dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc))
        row = dict(provider=cell(c, "provider"), plan=cell(c, "plan"), read=minute_or_day(rd0), read_at=rd0.timestamp() if rd0 else None, remaining=cell(c, "remaining"), url=cell(c, "url"), windows={})
        if old:
            used, resets = cell(c, "used"), cell(c, "resets"); row.update(used=used, resets=resets)
            wins, bare = cell_windows(used), used_pct_cell(used); rd = _cell_reset(resets, base) if resets else None; bind = max(wins, key=wins.get) if wins else None
            if not wins and bare is not None:
                kind = next((k for k, pat in (("monthly", r"\bmonth\b|renew|period"), ("weekly", r"\bweek\b"), ("daily", r"\bday\b"), ("5h", r"5[- ]?h|rolling")) if re.search(pat, used + " " + resets, re.I)), None)
                if kind: wins, bind = {kind: bare}, kind
                else: row["bare_pct"] = float(bare)
            for kind, pct in wins.items():
                kw = {"monthly": "month", "weekly": "week", "5h": "5.?h", "daily": "day"}.get(kind, kind)
                mm = re.search(rf"\b{kw}\w*[^;\n]*?\bresets?\b[^;\n]*", resets, re.I); rr = _cell_reset(mm[0], base) if mm else (rd if kind == bind else None)
                row["windows"][kind] = dict(kind=kind, pct=float(pct), reset=rr.timestamp() if rr else None, named=rr is not None, cell=used)
        else:
            wins = {w["kind"]: w for s in ("5h_daily", "weekly", "monthly") if (w := _window_cell(cell(c, s), s, base))}
            row["windows"] = wins; row["used"] = " ".join(cell(c, s) for s in ("5h_daily", "weekly", "monthly") if s in cols); row["resets"] = wins.get("monthly", {}).get("cell", "") or row["used"]
        rows.append(row)
    return f, rows


def lane_price(lane, conf, con, routing_source=None):
    """(plan_usd, period) from config lane keys, else the plan table's newest config-source row."""
    routing_source = routing_source or PULSE.get("routing_source")
    L = (conf or {}).get("lanes", {}).get(lane) or {}
    usd, per = L.get("plan_usd"), L.get("plan_period")
    if usd and per:
        return float(usd), str(per)
    r = row(con, "SELECT plan_usd, plan_period FROM lane_hist WHERE lane=? AND source=? ORDER BY ts DESC LIMIT 1",
            (lane, routing_source), default=None)
    if r and r[0]:
        return float(r[0]), str(r[1] or "month")
    return None, None


def _meter_lines(root):
    try: return (pathlib.Path(root) / "METERS.md").read_text().splitlines()
    except OSError: return []


def window_kind(w): return KIND_ALIAS.get(w) or (w if w in QWINS else None)


def quota_row(qrows, L):
    """The quota report row of a lane's provider, else None."""
    p = provider_name(L)
    return next((x for x in qrows if p and re.search(rf"\b{re.escape(p)}\b", x["provider"].lower())), None)


def meter_readings(lane, conf, root, con, now=None, route=None):
    """{window kind: used fraction} for one lane: METERS.md line (lane or its gateway), then telemetry meter rows, then the quota report cell."""
    route = route or PULSE.get("routing")
    root = pathlib.Path(root); L = (conf or {}).get("lanes", {}).get(lane) or {}; gw = L.get("gateway") or lane
    now = as_utcnow(now); nts, out, best, resets = now.timestamp(), {}, None, {}
    for line in _meter_lines(root):
        if (line.split()[0] if line.split() else "") not in (lane, gw): continue
        m = route.meter_line(line, nts)
        if not m or route.meter_stale(m, nts, route.lane_windows(lane, L)): continue
        at = m.get("at") or 0
        if best is not None and at < best: continue
        if best is None or at > best: best, out, resets = at, {}, {}
        for k, v in m["used"].items():
            if kind := window_kind(k): out[kind] = float(v) / 100.0
        for k, e in (m.get("resets") or {}).items():
            if e and (kind := window_kind(k)): resets[kind] = e
    for w, ts, u in rows(con, "SELECT window, ts, used_frac FROM meter WHERE lane=? ORDER BY ts DESC", (lane,), default=[]):
        kind = window_kind(w)
        if not kind or u is None or kind in out: continue
        try: at = route._ts(ts, nts)
        except Exception: at = None
        if at is None or (nts - at) / 3600 > route.QWIN_S.get(kind, 86400) / 3600: continue
        out[kind] = float(u)
    f, qrows = quota_report_rows(root, now); r = quota_row(qrows, L)
    if r:
        at = r.get("read_at")
        for kind, w in (r.get("windows") or {}).items():
            if w.get("pct") is None: continue
            if w.get("named") and w.get("reset"):
                if w["reset"] <= nts: continue
                resets.setdefault(kind, w["reset"])
            elif at is None or nts - at > route.QWIN_S.get(kind, 86400): continue
            out.setdefault(kind, w["pct"] / 100.0)
        if not any(k in out for k in QWINS) and r.get("bare_pct") is not None:
            kind = "monthly" if "monthly" in [w["kind"] for w in route.lane_windows(lane, L)] else QWINS[0]
            if at is not None and nts - at <= route.QWIN_S.get(kind, 86400): out.setdefault(kind, r["bare_pct"] / 100.0)
    return out, resets


def pick_window(readings, lane, conf, period, route=None):
    """The lane's own window reading: a window matching the plan period when it has one, else the tightest lane window with a reading."""
    route = route or PULSE.get("routing")
    L = (conf or {}).get("lanes", {}).get(lane) or {}
    wins = [w["kind"] for w in route.lane_windows(lane, L)]
    match = {"day": "daily", "week": "weekly", "month": "monthly", "year": "monthly"}.get(period)
    if match and match in wins and match in readings:
        return match
    for k in ("5h", "daily", "weekly", "monthly"):
        if k in wins and k in readings:
            return k
    return None


def lane_metered(lane, conf, root, con):
    """True when the lane has any quota meter source: a METERS.md line, a telemetry meter row, or a quota-report read with numbers."""
    root = pathlib.Path(root); L = (conf or {}).get("lanes", {}).get(lane) or {}; gw = L.get("gateway") or lane
    if any((line.split()[0] if line.split() else "") in (lane, gw) and not line.startswith("#") for line in _meter_lines(root)): return True
    if scalar(con, "SELECT count(*) FROM meter WHERE lane=?", (lane,), default=0): return True
    f, qrows = quota_report_rows(root); r = quota_row(qrows, L)
    return bool(r and ("%" in (r.get("used") or "") or "$" in (r.get("used") or "")))


def value_rows(conf=None, now=None, root=None, con=None, tele=None, route=None, routing_source=None):
    """Fair value-per-dollar rows: projected jobs per full plan period from jobs since the plan cycle start over the
    quota fraction used, jobs/$ and tokens/$ over the plan price (measured spend per job for pay-as-you-go/credit lanes).
    The projected figure prints only at 5%+ quota used, else n/a with the raw jobs and spend so far."""
    tele = tele or PULSE.get("telemetry")
    route = route or PULSE.get("routing")
    routing_source = routing_source or PULSE.get("routing_source")
    conf = conf if conf is not None else route.load()
    root = pathlib.Path(root or tele.ROOT)
    now = now or dt.datetime.now(dt.timezone.utc)
    own = con is None
    if own and not tele.db_path().exists():   # no job has run yet: nothing to weigh, and not an error
        return {}, dict(median_used=None, band=[], standard=None, box_usd_per_hour=conf.get("agent37", {}).get("usd_per_hour"))
    con = con or tele.open_ro()
    per = lambda a, b: a / b if a and b else None
    try:
        rows_, lanes = {}, conf.get("lanes", {})
        f, qrows = quota_report_rows(root); PAYG = payg_lanes(lanes)
        todo = [k for k, v in lanes.items() if v.get("plan_usd") and v.get("plan_period")] + list(PAYG)
        for lane in sorted(set(todo)):
            usd, period = lane_price(lane, conf, con, routing_source)
            payg, L = lane in PAYG, lanes[lane]
            readings, resets = meter_readings(lane, conf, root, con, now, route)
            win = pick_window(readings, lane, conf, period, route); used = readings.get(win) if win else None
            pd = PLAN_PERIOD_DAYS.get(period or "month", 30)
            qrow = quota_row(qrows, L)
            renewal = parse_day((qrow or {}).get("resets", ""), now) if qrow else None
            if renewal is None: renewal = plan_renewal(L, now, pd)
            resetkd = {"month": "monthly", "week": "weekly", "day": "daily", "year": "monthly"}.get(period)
            if resetkd and resetkd in resets: renewal = renewal or dt.datetime.fromtimestamp(resets[resetkd], dt.timezone.utc)
            start = now - dt.timedelta(days=pd)
            if renewal:
                n = 1
                while renewal - dt.timedelta(days=pd * n) > now and n < 12: n += 1
                start = renewal - dt.timedelta(days=pd * n)
            roll = job_cost_rollup(con, lane, iso_minute(start), success_expr="ok")
            jobs, ok, landed, tokens, spend, nullc = (roll[k] for k in ("jobs", "ok", "landed", "tokens", "billed", "cost_null"))
            row_ = dict(lane=lane, flat=flat_lane(L), plan_usd=usd, period=period, payg=payg, used=used, win=win, renewal=renewal, start=start,
                        jobs=jobs, ok=ok, tokens=tokens, spend=spend, nullcost=nullc or 0, readings={k: round(v, 4) for k, v in readings.items()})
            metered = bool(readings) or lane_metered(lane, conf, root, con)
            pc, share, basis = plan_cost(usd, pd, used=used, elapsed_days=(now - start).total_seconds() / 86400) if usd and not payg else (None, None, None)
            cost = pc if pc is not None else spend
            row_.update(landed=landed, cost=cost, cost_basis=basis or "cash", plan_share=share, cost_per_ok=per(cost, ok), cost_per_landed=per(cost, landed))
            if payg:
                row_.update(cost_per_job=per(spend, jobs), jobs_per_usd=per(jobs, spend), tokens_per_usd=tokens / spend if spend else None, projected_jobs=None)
            elif usd:
                if not metered:
                    row_.update(not_metered=True, jobs_per_usd=per(jobs, usd), tokens_per_usd=per(tokens, usd), projected_jobs=None)
                elif used is not None and used >= 0.05:
                    row_.update(projected_jobs=jobs / used, projected_tokens=per(tokens, used), jobs_per_usd=(jobs / used) / usd, tokens_per_usd=per(tokens / used, usd))
                else:
                    row_.update(projected_jobs=None, jobs_per_usd=None, tokens_per_usd=None)
            rows_[lane] = row_
        m = median(r["used"] for r in rows_.values() if r.get("plan_usd") and not r.get("payg") and r.get("used") is not None)
        band = [r for r in rows_.values() if r.get("used") is not None and m is not None and abs(r["used"] - m) <= 0.10]
        for r in rows_.values(): r["band"] = r.get("used") is not None and m is not None and abs(r["used"] - m) <= 0.10
        standard = median(r["jobs_per_usd"] for r in band if r.get("jobs_per_usd") is not None)
        return rows_, dict(median_used=m, band=[r["lane"] for r in band], standard=standard, box_usd_per_hour=conf.get("agent37", {}).get("usd_per_hour"))
    finally:
        if own: con.close()


def save_value(rows_, band, root=None, now=None):
    """One row per lane per ISO week in VALUE.tsv (upserted: a week keeps one row per lane, older weeks stay for the trend)."""
    root = root or PULSE.get("ROOT")
    root = pathlib.Path(root); now = now or dt.datetime.now(dt.timezone.utc); week = f"{now.isocalendar()[0]}-W{now.isocalendar()[1]:02d}"; p = root / "VALUE.tsv"; p.parent.mkdir(parents=True, exist_ok=True)
    ls = p.read_text().splitlines() if p.exists() else []; body = [l for l in (ls[1:] if ls and ls[0].startswith("week\t") else ls) if not l.startswith(week + "\t")]
    cell = lambda r, k: "" if r.get(k) is None else f"{r[k]:.4f}" if isinstance(r[k], float) else str(r[k]); fmt = lambda v, s: "" if v is None else format(v, s)
    ro = [[week, lane, cell(r, "plan_usd"), r.get("period") or "", r.get("win") or "", fmt(None if r.get("used") is None else r["used"] * 100, ".1f"), str(r.get("jobs") or ""), cell(r, "spend"),
           fmt(r.get("projected_jobs"), ".1f"), fmt(r.get("jobs_per_usd"), ".2f"), fmt(r.get("tokens_per_usd"), ".0f"), fmt(r.get("cost_per_job"), ".4f"), "*" if r.get("band") else "",
           fmt(None if not band else band.get("standard"), ".2f"), str(r.get("landed") or 0), cell(r, "cost"), cell(r, "cost_per_ok"), cell(r, "cost_per_landed")] for lane, r in rows_.items()]
    p.write_text(tsv(VALUE_COLS, [l.split("\t") for l in body] + ro))
    return f"value: {len(ro)} rows -> {p.name} week {week}"


def value_lines(rows_, band):
    """The pulse VALUE block: one line per lane with the fair jobs/$ and the band standard."""
    o = ["-- VALUE (fair jobs per plan dollar; n/a under 5% quota used) --"]
    for lane in sorted(rows_):
        r = rows_[lane]; g = r.get; usd, per = g("plan_usd"), g("period"); plan = f"${usd:g}/{per}" if usd and per else ("credit" if g("payg") else "-")
        u = g("used"); q = "-" if u is None else f"{u*100:.0f}% {g('win') or ''}"; proj, jpu, tpu = g("projected_jobs"), g("jobs_per_usd"), g("tokens_per_usd")
        jobs, spend = g("jobs") or 0, g("spend") or 0.0; jc = f"jobs {jobs} since {r['start'].strftime('%m-%d')}" if g("start") else f"jobs {jobs}"; bd = "*band" if g("band") else ""
        if g("flat"):
            pc = f"plan ${usd:g}/{per or 'month'}" if usd else "plan free"
            o.append("  ".join(c for c in [lane, pc, f"q {q}", jc, "within plan, $0 marginal", "" if proj is None else f"proj {proj:.0f}", "" if jpu is None else f"jobs/$ {jpu:.2f}", bd] if c)); continue
        pj = g("cost_per_job")
        o.append("  ".join(c for c in [lane, f"plan {plan}", f"q {q}", jc, f"spend ${spend:.2f}" + (f"/job ${pj:.4f}" if pj is not None else "") + (" free" if g("payg") and spend == 0 else ""),
                          "not metered" if g("not_metered") else f"proj {proj:.0f}" if proj is not None else "proj n/a", "n/a" if jpu is None else f"jobs/$ {jpu:.2f}", "n/a" if tpu is None else f"tok/$ {tpu:,.0f}", bd] if c))
    if boxes := (band or {}).get("box_usd_per_hour"):
        o.append("agent37 box price  " + "  ".join(f"{k} ${v:g}/h" for k, v in boxes.items()))
    if band and band.get("standard") is not None:
        o.append(f"fair band (median used {band['median_used']*100:.0f}% flat-plan +/-10pts): {', '.join(band.get('band') or []) or 'none'} -> standard jobs/$ {band['standard']:.2f}")
    return o


PROVIDER_VALUE_COLS = ("provider", "plan", "window", "interval", "delta_pct", "plan_spend", "jobs", "landed",
                       "success_pct", "usd_per_job", "usd_per_landed", "usd_per_m_fresh", "usd_per_m_cache", "status")


def _meter_history(root, conf, route, nts):
    """{lane: [reading]} from every dated METERS.md line, keeping plan and reset timestamps for interval breaks."""
    lanes = conf.get("lanes") or {}
    aliases = {}
    for name, L in lanes.items():
        for tok in (name, (L or {}).get("gateway")):
            if tok: aliases[str(tok).lower()] = name
    if callable(getattr(route, "_lane_aliases", None)):
        try: aliases.update({str(k).lower(): v for k, v in route._lane_aliases(conf).items()})
        except Exception as exc: logging.getLogger(__name__).debug("lane aliases failed: %s", type(exc).__name__)
    out = collections.defaultdict(list)
    for line in _meter_lines(root):
        parts = line.split()
        if not parts or parts[0].startswith("#"): continue
        head = parts[0].lower(); lane = aliases.get(head) or (head if head in lanes else None)
        if not lane: continue
        try:
            m = route.go_meter(None, nts, text=line) if head == "go" else route.meter_line(line, nts)
        except Exception: m = None
        if not m or not m.get("dated") or m.get("at") is None: continue
        pm = re.search(r"(?:^|\s)plan=(.+?)(?=\s+[A-Za-z_][\w-]*=|$)", line)
        used = {}
        for k, v in (m.get("used") or {}).items():
            kind = window_kind(k) or (k if k in QWINS else None)
            if kind:
                try: used[kind] = float(v)
                except (TypeError, ValueError): pass
        if not used: continue
        out[lane].append(dict(at=float(m["at"]), used=used, resets=dict(m.get("resets") or {}),
                              plan=pm.group(1) if pm else "", line=line))
    browser = {str((L or {}).get("gateway") or name).lower(): name for name, L in lanes.items()
               if isinstance(L, dict) and L.get("meter") == "browser"}
    if browser:
        try: usage = (pathlib.Path(root) / "POOL_USAGE.tsv").read_text(errors="replace").splitlines()
        except OSError: usage = []
        pool = collections.defaultdict(list)
        for line in usage:
            parts = line.split()
            if len(parts) < 4 or not parts[0].isdigit() or parts[1].lower() not in browser: continue
            lane = browser[parts[1].lower()]
            used = {}
            for tok in parts[3:]:
                k, sep, v = tok.partition("=")
                if not sep: continue
                low = k.lower()
                kind = window_kind(low) or {"session": "daily", "rolling5h": "5h", "weekly7d": "weekly",
                                            "window5h": "5h"}.get(low)
                if not kind: continue
                try: x = float(v)
                except ValueError: continue
                if 0 <= x <= 1: used[kind] = x * 100.0
            if used:
                pool[lane].append(dict(at=float(parts[0]), used=used, resets={}, plan="", line=line))
        for lane, rs in pool.items():
            keep = [m for m in out.get(lane, []) if not any(abs(m["at"] - r["at"]) <= 300 for r in rs)]
            out[lane] = rs + keep
    return out


def _pick_meter_window(period, readings):
    """The window the value is read on: matching the plan period when present, else the longest window with readings."""
    match = {"day": "daily", "week": "weekly", "month": "monthly", "year": "monthly"}.get(period or "month")
    have = {k for r in readings for k in r["used"]}
    if match and match in have: return match
    for k in ("monthly", "weekly", "daily", "5h"):
        if k in have: return k
    return None


def _jobs_between(con, lane, t1_iso, t2_iso):
    """Jobs that ended in [t1,t2) for one lane, tokens split fresh (input+output) and cached (cache read+write)."""
    zero = dict(jobs=0, ok=0, landed=0, fresh=0, cache=0)
    if con is None: return zero
    have = _columns(con, "jobs")
    if not have or "ended" not in have or "lane" not in have: return zero
    col = lambda name, expr: expr if name in have else "0"
    fresh = f"{col('tok_in_fresh', 'coalesce(tok_in_fresh,0)')} + {col('tok_output', 'coalesce(tok_output,0)')}"
    cache = f"{col('tok_cache_read', 'coalesce(tok_cache_read,0)')} + {col('tok_cache_write', 'coalesce(tok_cache_write,0)')}"
    success = "coalesce(success,ok)" if "success" in have else "ok"
    landed = "coalesce(landed,0)" if "landed" in have else "0"
    try:
        got = con.execute(f"SELECT count(*), coalesce(sum(CASE WHEN {success}=1 THEN 1 ELSE 0 END),0), "
                          f"coalesce(sum({landed}),0), coalesce(sum({fresh}),0), coalesce(sum({cache}),0) "
                          "FROM jobs WHERE lane=? AND ended IS NOT NULL AND ended>=? AND ended<?", (lane, t1_iso, t2_iso)).fetchone()
    except sqlite3.Error:
        return zero
    return dict(zip(("jobs", "ok", "landed", "fresh", "cache"), (x or 0 for x in (got or ()))))


def provider_value_rows(conf=None, root=None, now=None, con=None, route=None):
    """Value per plan lane from the change in its meter between two readings divided by the work in telemetry between them.
    Plan $ = plan_usd * delta_fraction * (window_days / plan_period_days), i.e. plan_usd spread over the window the percent
    belongs to. A meter reset (percent drop or the window's reset time passing) or a plan change starts a new interval;
    a lane with no meter or fewer than two readings in its current interval is reported unmeasured."""
    route = route or PULSE.get("routing")
    conf = conf if conf is not None else (route.load() if route else {})
    root = pathlib.Path(root or PULSE.get("ROOT") or ".")
    now = as_utcnow(now); nts = now.timestamp()
    history = _meter_history(root, conf, route, nts)
    lanes = conf.get("lanes") or {}
    per = lambda a, b: (a / b) if a is not None and b else None
    out = []
    for lane in sorted(lanes):
        L = lanes.get(lane) or {}
        usd, period = L.get("plan_usd"), L.get("plan_period")
        if not usd and lane not in history: continue
        try: usd, period = lane_price(lane, conf, con, PULSE.get("routing_source")) if con is not None else (usd, period)
        except Exception as exc: logging.getLogger(__name__).debug("lane price failed: %s", type(exc).__name__)
        usd = float(usd) if usd else None
        provider = provider_name(L) or lane
        plan_label = f"${usd:g}/{period or 'month'}" if usd else "-"
        rs = sorted(history.get(lane, []), key=lambda r: r["at"])
        win = _pick_meter_window(period, rs)
        if not win:
            out.append(dict(lane=lane, provider=provider, plan=plan_label, plan_usd=usd, window=None, status="unmeasured",
                            reason="no meter")); continue
        by_at = {}
        for r in rs:
            if win in r["used"]: by_at[r["at"]] = r
        seq = [by_at[t] for t in sorted(by_at)]
        segments = []
        for r in seq:
            if not segments: segments.append([r]); continue
            prev = segments[-1][-1]
            reset_at = (prev["resets"].get(win) or 0)
            reset = (reset_at and reset_at <= r["at"]) or r["used"][win] < prev["used"][win]
            plan_changed = bool(prev["plan"] and r["plan"] and prev["plan"] != r["plan"])
            if reset or plan_changed: segments.append([r])
            else: segments[-1].append(r)
        seg = segments[-1] if segments else []
        if len(seg) < 2:
            out.append(dict(lane=lane, provider=provider, plan=plan_label, plan_usd=usd, window=win, status="unmeasured",
                            reason="one reading" if len(seg) == 1 else "no readings")); continue
        prev, cur = seg[-2], seg[-1]
        delta = cur["used"][win] - prev["used"][win]
        if delta < 0:
            out.append(dict(lane=lane, provider=provider, plan=plan_label, plan_usd=usd, window=win, status="unmeasured",
                            reason="meter reset")); continue
        window_days = route.QWIN_S.get(win, 86400) / 86400.0
        pd = PLAN_PERIOD_DAYS.get(period or "month", 30)
        plan_spend = usd * (delta / 100.0) * (window_days / pd) if usd is not None else None
        t1 = dt.datetime.fromtimestamp(prev["at"], UTC).strftime(ISO_MINUTE)
        t2 = dt.datetime.fromtimestamp(cur["at"], UTC).strftime(ISO_MINUTE)
        w = _jobs_between(con, lane, t1, t2)
        jobs, ok, landed, fresh, cache = (w[k] for k in ("jobs", "ok", "landed", "fresh", "cache"))
        out.append(dict(lane=lane, provider=provider, plan=plan_label, plan_usd=usd, window=win, status="measured",
                        t1=t1, t2=t2, delta_pct=delta, plan_spend=plan_spend, jobs=jobs, ok=ok, landed=landed,
                        fresh=fresh, cache=cache,
                        success_pct=(100.0 * ok / jobs) if jobs else None,
                        usd_per_job=per(plan_spend, jobs), usd_per_landed=per(plan_spend, landed),
                        usd_per_m_fresh=(plan_spend * 1e6 / fresh) if plan_spend is not None and fresh else None,
                        usd_per_m_cache=(plan_spend * 1e6 / cache) if plan_spend is not None and cache else None))
    return sorted(out, key=lambda r: (r["provider"], r["lane"]))


def _val(v, spec):
    return "-" if v is None else format(v, spec)


def provider_value_lines(rows_):
    """Markdown table of the value per provider; lanes with no meter or one reading print unmeasured."""
    head = ["provider", "lane", "plan", "window", "interval UTC", "delta %", "plan $", "jobs", "landed", "success %",
            "$/job", "$/landed", "$/M fresh", "$/M cache", "status"]
    out = ["| " + " | ".join(head) + " |", "|" + "|".join(["---"] * len(head)) + "|"]
    for r in rows_:
        if r.get("status") != "measured":
            cells = [r["provider"], r["lane"], r["plan"], r.get("window") or "-", "-"] + ["-"] * 9 + ["unmeasured"]
        else:
            cells = [r["provider"], r["lane"], r["plan"], r["window"], f"{r['t1']}..{r['t2']}",
                     _val(r.get("delta_pct"), ".1f"), _val(r.get("plan_spend"), ".4f"), str(r.get("jobs", 0)),
                     str(r.get("landed", 0)), _val(r.get("success_pct"), ".1f"), _val(r.get("usd_per_job"), ".4f"),
                     _val(r.get("usd_per_landed"), ".4f"), _val(r.get("usd_per_m_fresh"), ".4f"),
                     _val(r.get("usd_per_m_cache"), ".4f"), "measured"]
        out.append("| " + " | ".join(cells) + " |")
    return out


def provider_value_report_path(conf=None, root=None):
    base = settings.path("site.priv_reports", conf)
    return (base / "VALUE_PER_PROVIDER.md") if base else pathlib.Path(root or PULSE.get("ROOT") or ".") / "VALUE_PER_PROVIDER.md"


def save_provider_value(rows_, conf=None, root=None, now=None, out=None):
    """Write VALUE_PER_PROVIDER.md (default: site.priv_reports); the result table opens the file."""
    now = as_utcnow(now); path = pathlib.Path(out) if out else provider_value_report_path(conf, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    head = [f"# Value per provider (reading {now.strftime(ISO_MINUTE)})", ""]
    note = ["", "Plan $ = plan_usd x meter delta% x window_days/plan_period_days. Work = telemetry jobs ended between the two readings; "
                "tokens fresh = input+output, cached = cache read+write. A meter reset or plan change starts a new interval."]
    path.write_text("\n".join(head + provider_value_lines(rows_) + note) + "\n")
    return path


def study_lines(root=None, days=7, now=None, tele=None):
    """The pulse swarm-study block, next to VALUE: per UTC day tokens from the jobs table (fresh and cache input apart),
    commits, jobs landed, lines added, tokens per landed commit and the top lanes. Commits/lines come from swarm_day's
    study when present; token totals never do: swarm_day only covers opencode session transcripts (~6% of all tokens)."""
    tele = tele or PULSE.get("telemetry")
    db = tele.db_path(root or tele.ROOT)
    if not db.exists(): return []
    cutoff = ((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    try:
        con = tele.open_ro(path=db); have = columns(con, "jobs")
        if not have: con.close(); return []
        fresh, cache, out = tele.token_parts_sql("j") if "tok_in_fresh" in have else ("coalesce(j.tokens_in,0)", "0", "coalesce(j.tokens_out,0)")
        q = f"substr(j.ended,1,10)"
        jrows = rows(con, f"SELECT {q} day, coalesce(sum({fresh}),0), coalesce(sum({cache}),0), coalesce(sum({out}),0), count(DISTINCT CASE WHEN coalesce(j.landed,0)=1 THEN coalesce(j.brief_id,j.job,j.id) END) FROM jobs j WHERE j.ended IS NOT NULL AND {q}>=? GROUP BY 1", (cutoff,))
        tp = f"{fresh}+{cache}+{out}"
        top = {}
        for day, lane in rows(con, f"SELECT dur, lane FROM (SELECT {q} dur, j.lane lane, sum({tp}) tok, row_number() OVER (PARTITION BY {q} ORDER BY sum({tp}) DESC, j.lane) rn FROM jobs j WHERE j.ended IS NOT NULL AND {q}>=? AND j.lane IS NOT NULL GROUP BY 1,2) WHERE rn<=3 ORDER BY dur, rn", (cutoff,)):
            top.setdefault(day, []).append(lane)
        study = {day: (com or 0, jobs or 0, code or 0) for day, com, jobs, code in rows(con, "SELECT day, sum(commits_landed), sum(jobs_landed), sum(code_added) FROM swarm_day WHERE day>=? GROUP BY day", (cutoff,), default=[])}
        con.close()
    except sqlite3.Error as e:
        return [] if "no such table" in str(e) else [f"-- swarm study -- {type(e).__name__}: {e}"]
    days_all = sorted({d for d, *_ in jrows} | set(study))
    if not days_all: return []
    jobs_day = {d: (f, c, o, nj) for d, f, c, o, nj in jrows}; tk = lambda n: fmt_tokens(n or 0, billion_nd=2, thousand_nd=0)
    outl = [f"-- swarm study (last {days}d: tokens/day from jobs: fresh | cache | out | tok incl cache | excl cache | commits/day | jobs landed/day | lines added/day | tok/landed commit | top lanes) --"]
    for day in days_all:
        fresh, cache, out, nj = jobs_day.get(day, (0, 0, 0, 0)); inc, exc = fresh + cache + out, fresh + out
        com, sj, code = study.get(day, (0, 0, 0)); jobs = nj or sj; tpc = inc / com if com else None
        outl.append(f"{day} tok {tk(inc)} fresh {tk(fresh)} cache {tk(cache)} out {tk(out)} incl-cache {tk(inc)} excl-cache {tk(exc)} commits {com} jobs-landed {jobs} lines+ {code} tok/commit {tk(tpc) if tpc else '-'} top {', '.join(top.get(day, [])[:3]) or '-'}")
    return outl


def _git_out(repo, *a):
    return _rework._git_default(repo, *a)


def rework_counts(repo, shas, days=3, cache=None):
    """Classify landed shas by later main history: kept, fixed later or reverted; the git walk lives in addons/rework."""
    _rework.GIT = _git_out
    return _rework.rework_counts(repo, shas, days=days, cache=cache)


def rework_line(days=7, root=None, now=None, tele=None):
    """One `swarm study` line: the landed commits in the window classed kept, fixed later or reverted."""
    tele = tele or PULSE.get("telemetry")
    root = pathlib.Path(root or tele.ROOT)
    cutoff = ((now or dt.datetime.now(UTC)) - dt.timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    try:
        con = _connect(tele.db_path(root))
        try: rows_ = con.execute("SELECT repo, merge_sha FROM lands WHERE coalesce(merge_sha,'')!='' AND ts>=? ORDER BY repo", (cutoff,)).fetchall()
        finally: con.close()
    except (sqlite3.Error, OSError) as e: return f"rework: {type(e).__name__}: {e}"
    by_repo = collections.OrderedDict()
    for repo, sha in rows_: by_repo.setdefault(repo or "", []).append(sha)
    got = collections.Counter()
    for repo, shas in by_repo.items():
        r = rework_counts(repo, shas)
        for k in ("landed", "kept", "fixed", "reverted"): got[k] += r[k]
    pct = round(100.0 * (got["fixed"] + got["reverted"]) / got["landed"], 1) if got["landed"] else 0.0
    return f"rework: landed={got['landed']} kept={got['kept']} fixed={got['fixed']} reverted={got['reverted']} reworked={pct}%"


def operator_tz(tz=None, routing_load=None):
    """The operator-zone day timezone: explicit arg, SWARM_TZ, ops.timezone, else the host local zone."""
    routing_load = routing_load or getattr(PULSE.get("routing"), "load", None)
    if tz is not None:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz) if isinstance(tz, str) else tz
    name = os.environ.get("SWARM_TZ")
    if not name and routing_load is not None:
        try: name = settings.get("ops.timezone", routing_load())
        except BaseException: name = None
    if name:
        from zoneinfo import ZoneInfo
        try: return ZoneInfo(str(name))
        except (ValueError, KeyError): pass
    return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def daily_rows(root=None, now=None, days=4, land_hours=6, tz=None, tele=None, routing_load=None):
    """Per operator-zone day rows from the telemetry store: jobs, briefs landed within land_hours of starting (equal-age rule),
    ok%, tokens fresh/out/cache-read per job and per landed brief, token-recording share, review share, Claude API cost."""
    tele = tele or PULSE.get("telemetry")
    routing_load = routing_load or getattr(PULSE.get("routing"), "load", None)
    root = pathlib.Path(root or tele.ROOT); db = tele.db_path(root)
    if not db.exists(): return []
    now = as_utcnow(now); zone = operator_tz(tz, routing_load); keep = [(now.astimezone(zone).date() - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    keep_set = set(keep); cutoff = iso_minute((now - dt.timedelta(days=days + 2)).astimezone(dt.timezone.utc))
    with contextlib.closing(tele.open_ro(path=db)) as con:
        if not columns(con, "jobs"): return []
        jobs = dict_rows(con, "SELECT * FROM jobs WHERE ended IS NOT NULL AND ended>=?", (cutoff,))
        lcols = "l.repo, l.merge_sha" if {"repo", "merge_sha"} <= columns(con, "lands") else "'' repo, '' merge_sha"
        lrows = rows(con, f"SELECT l.brief_id, l.ts, l.job_row_id, {lcols} FROM lands l LEFT JOIN jobs j ON j.id=l.job_row_id", default=[])
        claude_rows = rows(con, "SELECT day, sum(coalesce(cost_usd,0)) FROM claude_usage GROUP BY day", default=[]) if columns(con, "claude_usage") else []
    by_id = {r.get("id"): r for r in jobs}; by_b = {}
    _ts, pt = {}, lambda v: _ts[v] if v in _ts else _ts.setdefault(v, parse_ts(v))
    for r in jobs:
        if r.get("brief_id"): by_b.setdefault(r["brief_id"], []).append(r)
    A = {d: dict(day=d, jobs=0, base=0, ok=0, fresh=None, out=None, cr=None, tok_jobs=0, review=0, claude=0.0, landed=set(), shas=[], ended=set(), kind={"work": None, "review": None, "rebase": None}) for d in keep}
    for day, cost in claude_rows:
        if str(day)[:10] in A: A[str(day)[:10]]["claude"] += cost or 0.0
    D = lambda v: (t.astimezone(zone).date().isoformat() if (t := pt(v)) else None)
    K = lambda r: ("review" if r.get("brief_type") == "review" or r.get("kind") == "rv" or str(r.get("job") or "").startswith("rv") else
                   "rebase" if str(r.get("job") or "").startswith(("rb-", "rbb-", "res-", "resb-", "land-", "prep-land-", "bundle-")) else "work")
    bstat = {}
    for r in jobs:
        b, day = r.get("brief_id"), D(r.get("ended"))
        if not b or not day: continue
        st = bstat.setdefault(b, {"day": day, "ok": False})
        st["day"] = max(st["day"], day)
        okv = r.get("success") if r.get("success") is not None else r.get("ok")
        if (r.get("fail_cause") or "") not in _tv.RESTART_CAUSES and okv: st["ok"] = True
    for r in jobs:
        et = pt(r.get("ended")); day = D(r.get("ended"))
        if not et or day not in keep_set: continue
        a = A[day]; a["jobs"] += 1
        if (r.get("fail_cause") or "") not in _tv.RESTART_CAUSES:
            a["base"] += 1
            if r.get("ok") if r.get("ok") is not None else r.get("success"): a["ok"] += 1
        f, o, cr, rec = job_token_parts(r)
        if rec:
            a["fresh"] = (a["fresh"] or 0) + (f or 0); a["out"] = (a["out"] or 0) + (o or 0); a["cr"] = (a["cr"] or 0) + (cr or 0)
            k = K(r); a["kind"][k] = (a["kind"][k] or 0) + (f or 0) + (o or 0) + (cr or 0) + (r.get("tok_cache_write") or 0); a["tok_jobs"] += 1
        if r.get("brief_type") == "review" or r.get("kind") == "rv" or str(r.get("job") or "").startswith(("rv-", "rv2-")): a["review"] += 1
        if r.get("provider_key") == "anthropic api" or str(r.get("lane") or "").startswith("api"): a["claude"] += r.get("cost_usd") or 0.0
    allb = set()
    for brief, ts, rid, repo, sha in lrows:
        if not brief: continue
        allb.add(brief)
        j = by_id.get(rid) or next(iter(sorted(by_b.get(brief, []), key=lambda x: (x.get("ok") if x.get("ok") is not None else x.get("success") or 0, x.get("ended") or ""), reverse=True)), None)
        if not j: continue
        et = pt(j.get("ended")); day = D(j.get("ended"))
        if not et or day not in keep_set: continue
        if ((pt(ts) or et) - (pt(j.get("started")) or et)).total_seconds() / 3600 <= land_hours:
            A[day]["landed"].add(brief)
            if repo and sha: A[day]["shas"].append((repo, sha))
    for r in jobs:
        b = r.get("brief_id"); et = pt(r.get("ended")); day = D(r.get("ended"))
        if r.get("landed") != 1 or not b or b in allb or not et or day not in keep_set: continue
        if (et - (pt(r.get("started")) or et)).total_seconds() / 3600 <= land_hours: A[day]["landed"].add(b)
    q = lambda x, n: x / n if n and x is not None else None
    def sh(r):
        nj, nl = r["jobs"], len(r["landed"]); k = r["kind"]; cov = 100.0 * r["tok_jobs"] / nj if nj else None
        total = sum(v for v in k.values() if v is not None) if any(v is not None for v in k.values()) else None
        return dict(day=r["day"], jobs=nj, briefs_landed=nl, ok_pct=100.0 * r["ok"] / r["base"] if r["base"] else None, fresh_in=r["fresh"], tokens_out=r["out"], cache_read=r["cr"],
                    fresh_in_per_job=q(r["fresh"], nj), out_per_job=q(r["out"], nj), cache_read_per_job=q(r["cr"], nj), fresh_in_per_landed=q(r["fresh"], nl),
                    out_per_landed=q(r["out"], nl), cache_read_per_landed=q(r["cr"], nl), work_tok_per_landed=q(k["work"], nl), review_tok_per_landed=q(k["review"], nl),
                    rebase_tok_per_landed=q(k["rebase"], nl), total_tok_per_landed=q(total, nl),
                    tokens_recorded_pct=cov, comparable=bool(nl and cov is not None and cov >= NORTH_STAR_MIN_COVERAGE),
                    review_pct=100.0 * r["review"] / nj if nj else None, claude_api_usd=round(r["claude"], 6))
    for b, st in bstat.items():
        if st["day"] in keep_set: A[st["day"]]["ended"].add(b)
    landed_all = {b for a in A.values() for b in a["landed"]}; cache, out = {}, []
    for d in keep:
        a = A[d]
        if not (a["jobs"] or a["landed"] or a["claude"]): continue
        r, reps = sh(a), collections.defaultdict(list)
        for repo, sha in a["shas"]:
            if os.path.isdir(repo) and sha: reps[repo].append(sha)
        got = collections.Counter()
        for repo, shs in reps.items():
            g = rework_counts(repo, shs, cache=cache)
            for k in ("landed", "fixed", "reverted"): got[k] += g[k]
        measured = sum(len(v) for v in reps.values())
        r["accuracy_pct"] = round(100.0 * (got["fixed"] + got["reverted"]) / got["landed"], 1) if got["landed"] else None
        r["accuracy_cov_pct"] = round(100.0 * measured / len(a["landed"]), 1) if a["landed"] else None
        r["dropped_work"] = sum(1 for b in a["ended"] if not bstat[b]["ok"] and b not in landed_all)
        r["ended_briefs"] = len(a["ended"])
        out.append(r)
    return out


def claude_brief_rows(root=None, now=None, days=4, land_hours=6, tz=None, tele=None, routing_load=None, projects=None):
    """Per operator-zone day Claude assistant turns (usage records) and fresh tokens attributed to each brief landed within
    land_hours of starting. Unlike claude_usage (a day-level total), each landed brief's own job windows and ids are matched to
    transcript records with the same attribution ingest uses (telemetry_parse.claude_job_records), so turns/landed is per brief.
    A brief with no matching transcript counts in briefs_landed but not in claude_briefs; missing usage stays missing, never zero."""
    tele = tele or PULSE.get("telemetry")
    routing_load = routing_load or getattr(PULSE.get("routing"), "load", None)
    root = pathlib.Path(root or tele.ROOT); db = tele.db_path(root)
    if not db.exists(): return []
    now = as_utcnow(now); zone = operator_tz(tz, routing_load)
    keep = [(now.astimezone(zone).date() - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    keep_set = set(keep); cutoff = iso_minute((now - dt.timedelta(days=days + 2)).astimezone(UTC))
    with contextlib.closing(tele.open_ro(path=db)) as con:
        if not columns(con, "jobs"): return []
        jobs = dict_rows(con, "SELECT * FROM jobs WHERE ended IS NOT NULL AND ended>=?", (cutoff,))
        lrows = rows(con, "SELECT l.brief_id, l.ts, l.job_row_id FROM lands l", default=[])
    from swarm.core import telemetry_parse as _tp
    _ts, pt = {}, lambda v: _ts[v] if v in _ts else _ts.setdefault(v, _parse_ts(v))
    D = lambda v: (t.astimezone(zone).date().isoformat() if (t := pt(v)) else None)
    by_id = {r.get("id"): r for r in jobs}; by_b = collections.defaultdict(list)
    for r in jobs:
        if r.get("brief_id"): by_b[r["brief_id"]].append(r)
    allb, landed = set(), {}   # brief -> (day, representative job)
    for brief, ts, rid in lrows:
        if not brief: continue
        allb.add(brief)
        j = by_id.get(rid) or next(iter(sorted(by_b.get(brief, []), key=lambda x: (x.get("ok") if x.get("ok") is not None else x.get("success") or 0, x.get("ended") or ""), reverse=True)), None)
        if not j: continue
        et = pt(j.get("ended")); day = D(j.get("ended"))
        if not et or day not in keep_set: continue
        if ((pt(ts) or et) - (pt(j.get("started")) or et)).total_seconds() / 3600 <= land_hours:
            landed[brief] = (day, j)
    for r in jobs:
        b = r.get("brief_id"); et = pt(r.get("ended")); day = D(r.get("ended"))
        if r.get("landed") != 1 or not b or b in allb or not et or day not in keep_set: continue
        if (et - (pt(r.get("started")) or et)).total_seconds() / 3600 <= land_hours:
            landed.setdefault(b, (day, r))
    recs = _tp._claude_records(projects=projects, max_age_d=days + 3) if landed else []
    A = {d: dict(day=d, briefs_landed=0, claude_briefs=0, claude_msgs=0, fresh_in=0, tokens_out=0, cache_read=0, cost_usd=0.0) for d in keep}
    for brief, (day, _j) in landed.items():
        a = A[day]; a["briefs_landed"] += 1; seen = set()
        for j in by_b.get(brief, []):
            st, en = pt(j.get("started")), pt(j.get("ended"))
            if not st or not en: continue
            for rec in _tp.claude_job_records(recs, j.get("job") or j.get("id"), st, en):
                if id(rec) in seen: continue
                seen.add(id(rec))
                a["claude_msgs"] += 1; a["fresh_in"] += rec["input_tokens"]; a["tokens_out"] += rec["output_tokens"]
                a["cache_read"] += rec["cache_read"]; a["cost_usd"] += rec["cost_usd"]
        if seen: a["claude_briefs"] += 1
    q = lambda x, n: x / n if n else None
    out = []
    for d in keep:
        a = A[d]
        if not (a["briefs_landed"] or a["claude_msgs"]): continue
        n = a["briefs_landed"]
        a.update(turns_per_landed=q(a["claude_msgs"], n), fresh_in_per_landed=q(a["fresh_in"], n), out_per_landed=q(a["tokens_out"], n),
                 cache_read_per_landed=q(a["cache_read"], n), cost_per_landed=q(a["cost_usd"], n),
                 claude_coverage_pct=100.0 * a["claude_briefs"] / n if n else None, claude_api_usd=round(a["cost_usd"], 6))
        out.append(a)
    return out


def daily_lines(root=None, days=4, now=None, land_hours=6, tz=None, tele=None, routing_load=None):
    """The quota-pulse daily scorecard block: one line per operator-zone day, equal-age landed rule, no commits or tok/s goals."""
    tele = tele or PULSE.get("telemetry")
    routing_load = routing_load or getattr(PULSE.get("routing"), "load", None)
    rows_ = daily_rows(root, now, days, land_hours, tz, tele, routing_load); dtok = lambda v: fmt_tokens(v, thousand_nd=0, small_nd=0)
    if not rows_: return []
    z = operator_tz(tz, routing_load); zone = getattr(z, "key", str(z))
    out = [f"-- daily scorecard ({zone} day; landed = landed within {land_hours:g}h of starting; tok/job & tok/landed = fresh,out,cache-read) --"]
    for r in rows_:
        out.append(f"{r['day']} jobs {r['jobs']} land {r['briefs_landed']} ok {pct(r['ok_pct'])} | tok/job {dtok(r['fresh_in_per_job'])} {dtok(r['out_per_job'])} {dtok(r['cache_read_per_job'])} | tok/land {dtok(r['fresh_in_per_landed'])} {dtok(r['out_per_landed'])} {dtok(r['cache_read_per_landed'])} | tok/land kind work {dtok(r['work_tok_per_landed'])} review {dtok(r['review_tok_per_landed'])} rebase {dtok(r['rebase_tok_per_landed'])} | tok% {pct(r['tokens_recorded_pct'])} rev% {pct(r['review_pct'])} | claude API ${r['claude_api_usd']:.2f}")
    return out


def north_star_line(r):
    """One north-star line: job-level tokens per landed job split work/review/rebase with n and token coverage; below 80% not scored.
    Beside it, the accuracy guard (landed shas fixed/reverted within 3d, with merge_sha coverage) and dropped work (briefs ended with no success and not landed)."""
    dtok = lambda v: fmt_tokens(v, thousand_nd=0, small_nd=0)
    cov, n = r.get("tokens_recorded_pct"), r.get("briefs_landed") or 0
    guards = f"reworked {pct(r.get('accuracy_pct'))} (landed, then fixed or reverted; lower is better; recent days still rising) cov {pct(r.get('accuracy_cov_pct'))} drop {r.get('dropped_work', 0)}/{r.get('ended_briefs', 0)} briefs"
    if not r.get("comparable"):
        why = "no landed jobs" if not n else f"< {NORTH_STAR_MIN_COVERAGE:g}% coverage"
        return f"north {r.get('day')} n {n} coverage {pct(cov)} not comparable ({why}) | {guards}"
    return (f"north {r['day']} n {n} coverage {pct(cov)} tok/landed work {dtok(r['work_tok_per_landed'])} "
            f"review {dtok(r['review_tok_per_landed'])} rebase {dtok(r['rebase_tok_per_landed'])} total {dtok(r['total_tok_per_landed'])} | {guards}")


def north_star_lines(root=None, days=4, now=None, land_hours=6, tz=None, tele=None, routing_load=None):
    """The north-star block: one line per day from daily_rows; missing tokens stay missing and low-coverage days are not comparable."""
    rs = daily_rows(root, now, days, land_hours, tz, tele, routing_load)
    if not rs: return []
    return [f"-- north star (tokens per landed job from jobs telemetry; comparable at >= {NORTH_STAR_MIN_COVERAGE:g}% token coverage; missing tokens are missing, never zero) --",
            *(north_star_line(r) for r in rs)]


def save_daily(root=None, now=None, days=4, land_hours=6, tz=None, tele=None, routing_load=None):
    """Write DAILY_SCORECARD.tsv from the telemetry store; returns a one-line receipt (no file when there is nothing yet)."""
    tele = tele or PULSE.get("telemetry")
    routing_load = routing_load or getattr(PULSE.get("routing"), "load", None)
    rs = daily_rows(root, now, days, land_hours, tz, tele, routing_load)
    if not rs: return "daily scorecard: 0 rows"
    p = pathlib.Path(root or tele.ROOT) / "DAILY_SCORECARD.tsv"
    cell = lambda v: "" if v is None else f"{v:.4f}" if isinstance(v, float) else str(v)
    p.write_text(tsv(DAILY_COLS, [[cell(r.get(c)) for c in DAILY_COLS] for r in rs]))
    return f"daily scorecard: {len(rs)} rows -> {p.name}"


def provider_render(rows_, now=None, value=None, band=None, model_rows=None, failure_rows=None, tele=None):
    tele = tele or PULSE.get("telemetry")
    now = now or dt.datetime.now(dt.timezone.utc)
    tps_med, cpo_med = verdicts(rows_)
    out = [f"# Provider verdict, {now:%Y-%m-%d %H:%M} UTC", "",
           f"Last 7 days from {tele.db_path(tele.ROOT).name}. Comparable medians: {fmt(tps_med)} tokens/s, {fmt(cpo_med)} USD per success.", ""]
    lrows = []
    for r in rows_:
        c = ", ".join(f"{k} {r['causes'][k]}" for k in tele.CAUSES if r["causes"][k]); c = ", ".join(x for x in (c, f"restart {r['restarts']}" if r["restarts"] else "") if x) or "-"
        pl = f"free model, ${r['plan_usd']:g} plan" if r.get("free_model") and r["plan_usd"] else f"{r['plan_usd']:g}/{r['period']}" if r["plan_usd"] and r["period"] else f"{r['plan_usd']:g}" if r["plan_usd"] else "-"
        op, on = r["conc"]; v = (value or {}).get(r["lane"], {}); fv = v.get("jobs_per_usd"); ppj = f"{r['plan_per_job']:.2f}" if r.get("plan_per_job") is not None else "-"
        lrows.append(md_row([r["lane"], r["jobs"], pct(r["success_pct"]), pct(r["nochange_pct"]), c, fmt(r["med_tps"]), f"{r['tokens']:,}", fmt(r["cost"]), pl, ppj, fmt(r["cost_per_m"]), fmt(r["cost_per_success"]), pct(r["land_pct"]), f"{op if op is not None else '-'}/{on if on is not None else '-'}", "-" if fv is None else f"{fv:.2f}", "*" if v.get("band") else "-", f"**{r['verdict']}**"]))
    out += md_table(["Lane", "Jobs", "Success%", "No-change%", "Fail causes", "Med tok/s", "Tokens", "Billed $", "Plan $", "Plan $/job",
                "$/1M tok", "$/success", "Landed%", "Concurrency ok/onset", "jobs/$ fair", "band", "Verdict"], lrows,
               "---|--:|--:|--:|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|--:|---|---")
    out += ["", "## By model x provider (7d)",
            "Same success metric as the lane table (no-change builds are not successes; run minutes, tok/s and $/success count successes only). "
            "`apples-to-apples` marks a model that runs on 2+ providers here (same model, different provider); the rest are different models and not comparable.", ""]
    out += md_table(["Model", "Provider", "Lineage", "Jobs", "Success%", "Avg min", "p90 min", "Tok/s", "$/success", "Compare"],
               [md_row([m["model"], m["provider"], m["lineage"], m["jobs"], pct(m["success_pct"]), fmt(m["avg_run_min"]),
                       fmt(m["p90_run_min"]), fmt(m["med_tps"]), fmt(m["cost_per_success"], 3), m["comparison"]]) for m in (model_rows or [])] or
               [md_row(["none", "-", "-", 0, "-", "-", "-", "-", "-", "-"])], "---|---|---|--:|--:|--:|--:|--:|--:|---")
    out += ["", "## Failures by provider x model x cause (7d)",
            "Share is of that provider's jobs in the same window (jobs table); failed and no-change builds both count.", ""]
    out += md_table(["Provider", "Model", "Cause", "Blame", "Count", "Share%", "First seen", "Last seen", "Example job"],
               [md_row([f["provider"], f["model"], f["cause"], f["blame"], f["count"], pct(f["share_pct"]),
                       f["first_seen"] or "-", f["last_seen"] or "-", f["example_job"] or "-"]) for f in (failure_rows or [])] or
               [md_row(["none", "-", "-", "-", 0, "-", "-", "-", "-"])], "---|---|---|---|--:|--:|---|---|---")
    return "\n".join(out + ["", "## Rules", RULES, ""])


def load_state(tele=None):
    tele = tele or PULSE.get("telemetry")
    try: d = json.loads((tele.ROOT / STATE).read_text())
    except (OSError, ValueError): return {}
    return d if isinstance(d, dict) else {}


def save_state(st, tele=None):
    tele = tele or PULSE.get("telemetry")
    p = tele.ROOT / STATE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st, sort_keys=True))


def run(con=None, now=None, tele=None, route=None, notify_fn=None, routing_source=None):
    """Read the telemetry store and (re)write reports/PROVIDER_VERDICT.md; returns the receipt line."""
    tele = tele or PULSE.get("telemetry")
    route = route or PULSE.get("routing")
    routing_source = routing_source or PULSE.get("routing_source")
    notify_fn = notify_fn or PULSE.get("notify_once")
    own = con is None; con = con or tele.open_ro()
    try:
        cfg = route.load(); rows_ = provider_collect(con, now, tele, cfg.get("lanes", {})); vrows, band = value_rows(cfg, now, tele.ROOT, con, tele, route, routing_source)
        save_value(vrows, band, tele.ROOT, now); since = iso_minute((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=7)); lanes = cfg.get("lanes", {})
        mrows = tele.model_provider_rows(con, now, since=since, lanes=lanes); frows = tele.failure_rows(con, now, since=since, lanes=lanes)
    finally:
        if own: con.close()
    path = tele.ROOT / "reports" / "PROVIDER_VERDICT.md"; path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(provider_render(rows_, now, vrows, band, mrows, frows, tele))
    st = load_state(tele); prev, kept = st.setdefault("verdicts", {}), st.setdefault("keep_notified", {}); ts = (now or dt.datetime.now(dt.timezone.utc)).timestamp()
    for r in rows_:
        lane = r["lane"]
        if r["verdict"] == "KEEP" and prev.get(lane) == "TOO-FEW-JOBS" and lane not in kept:
            if not notify_fn(st, f"provider-keep:{lane}", f"lane {lane} reached KEEP: consider a higher cap or earlier position", ts): continue
            kept[lane] = ts
        prev[lane] = r["verdict"]
    save_state(st, tele)
    return f"provider verdict: {len(rows_)} lanes -> {path.name}"


# ---------------------------------------------------------------- routing blocks in the docs
def doc_line(R):
    L = R["lanes"]
    parts = [f"{kind}: " + " -> ".join(f"{n}({L[n]['cap']})" for n in order) for kind, order in R["kinds"].items()]
    return f"Swarm lanes (generated from {PULSE.get('routing_source')}, session cap in brackets; public-only: " + ", ".join(n for n, l in L.items() if l["privacy"] != "any") + "): " + "; ".join(parts) + "."

def doc_table(R):
    rows = ["| Kind | Lanes in order (tool/model, privacy, cap, time limit) |", "|---|---|"]
    for kind, order in R["kinds"].items():
        cells = [f"`{n}` ({l['tool']}{'/' + l['model'] if l['model'] else ''}, {l['privacy']}, {l['cap']}, {l['time_limit_s'] // 60} min)" for n in order for l in [R["lanes"][n]]]
        rows.append(f"| {kind} | " + " -> ".join(cells) + " |")
    return "\n".join(rows)

def render_doc(path, R):
    s = open(path).read()
    body = doc_table(R) if path.endswith("SKILL.md") else doc_line(R)
    new, n = re.subn(r"(<!-- routing:begin -->).*?(<!-- routing:end -->)", lambda m: f"{m[1]}\n{body}\n{m[2]}", s, flags=re.S)
    if not n: raise SystemExit(f"{path}: no routing markers")
    open(path, "w").write(new)

from swarm.addons import _after, _lock
with _lock: _hooks = _after.pop(__name__, ())
for _hook in _hooks: _hook(sys.modules[__name__])
