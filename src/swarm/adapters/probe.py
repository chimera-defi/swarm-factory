"""Quota and meter readings for the adapters: read meters.json / METERS.md / POOL_USAGE.tsv and the telemetry meter"""
import contextlib
import datetime as dt
import json
import math
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from swarm.core import config as _config, paths as _paths, secrets as _secrets, settings, tools

_DB = "telemetry" + ".db"   # the meter table's file name; the composition root overrides it, so this file never names its state

_quota = None        # swarm.core.quota: window/reset/kind math
_load = None         # routing.load: the config dict when no cfg is passed
_lane_held = None    # routing.lane_held: a lane or its provider held past now
_providers = None    # () -> swarm.addons.reports: the QUOTA_CHROME report rows
_db = _DB

# quota names this module uses; bound onto the module by configure() so the ported bodies stay verbatim.
_QUOTA_NAMES = ("quota_windows", "is_free_lane", "_ts", "QUOTA_WIN_S", "_kind_from_label", "_norm_kind",
                "go_meter", "meter_line", "_parse_resets", "reading_reset", "lane_kind",
                "quota_target", "iso_ts", "GO_STALE_S", "window_of")


def configure(quota=None, load=None, lane_held=None, providers=None, db=None):
    """Wire what this adapter must not import. Called once by the composition root (routing) at import; a test may call
    it directly. load/providers may be a callable; a plain value is wrapped."""
    global _quota, _load, _lane_held, _providers, _db
    if quota is not None:
        _quota = quota
        for name in _QUOTA_NAMES:
            globals()[name] = getattr(quota, name, None)
    if load is not None:
        _load = load if callable(load) else (lambda: load)
    if lane_held is not None:
        _lane_held = lane_held
    if providers is not None:
        _providers = providers
    if db is not None:
        _db = db


def boost_line(L, now=None):
    """'Ultra Fast until HH:MMZ' (or 'MM-DD HH:MMZ' when not today) while the lane's timed boost is active, else None."""
    b = L.get("boost")
    if not isinstance(b, dict) or not b.get("model"): return None
    now = now or time.time(); u = b.get("until", 0)
    if isinstance(u, str): u = _ts(u, now)
    if u is None or now >= u: return None
    tu, tn = time.gmtime(u), time.gmtime(now)
    fmt = "%H:%MZ" if (tu.tm_year, tu.tm_yday) == (tn.tm_year, tn.tm_yday) else "%m-%d %H:%MZ"
    return "Ultra Fast until " + time.strftime(fmt, tu)

def _usage_vals(tokens):
    try: return {k: float(v) for k, _, v in (tok.partition("=") for tok in tokens)}
    except ValueError: return None

def _usage_row(root, gw, need=()):
    """Newest POOL_USAGE.tsv row for gateway as (epoch, vals), or None when missing/unreadable/bad."""
    try: lines = (pathlib.Path(root) / "POOL_USAGE.tsv").read_text(errors="replace").splitlines()
    except OSError: return None
    p = next((x.split() for x in reversed(lines) if len(x.split()) >= 2 and x.split()[1] == gw), None)
    if not p or len(p) < 4 or not p[0].isdigit(): return None
    vals = _usage_vals(p[3:])
    if vals is None or any(not math.isfinite(x) or (k != "balance" and not 0 <= x <= 1) for k, x in vals.items()): return None
    return (int(p[0]), vals) if all(k in vals for k in need) else None

_HOLDS = {}   # pauses.json -> ((mtime_ns, size), holds): read once per POOL_USAGE row otherwise

def _hold_until(root, L, now):
    p = pathlib.Path(root) / "pauses.json"
    try:
        s = p.stat(); key = (s.st_mtime_ns, s.st_size, s.st_ino); hit = _HOLDS.get(str(p))
        if not hit or hit[0] != key:
            hit = (key, json.loads(p.read_text()).get("holds") or {})
            if time.time_ns() - s.st_mtime_ns > 50_000_000: _HOLDS[str(p)] = hit   # as in paths.quota_reports
        h = float(hit[1].get(L.get("gateway")) or 0)
    except (OSError, ValueError, TypeError, AttributeError): return 0
    return h if h > now else 0

def _fresh_usage(lane, L, root, ts, vals, now):
    """A POOL_USAGE row older than GO_STALE_S stays valid under a planned skip."""
    if now - ts <= GO_STALE_S: return True
    if _hold_until(root, L, now): return True
    if settings.lane(L, "meter") == "browser":
        if not all(k in vals for k in ("monthly", "session")) or not boost_line(L, now): return False
        return now - ts <= (2 if vals["session"] >= 0.60 or vals["monthly"] >= 0.80 else 6) * 3600 + 3600
    return any(v >= 0.98 and k != "balance" for k, v in vals.items()) and any(reading_reset(w, ts) > now for w in quota_windows(L, lane))

def due(lane, root=None, cfg=None, now=None, held=None, reset=None):
    """(due, reason) for a plan meter read: a browser meter skips while a timed boost is on (6 h / 2 h high use), hourly after; other plan meters skip while spent/held with a future reset."""
    root = pathlib.Path(root or "."); now = _now(now)
    cfg = cfg or _load(); L = (cfg.get("lanes") or {}).get(lane)
    if not isinstance(L, dict): return True, "no lane config"
    gw = L.get("gateway") or lane; hold = _hold_until(root, L, now)
    if settings.lane(L, "meter") == "browser":
        r = max(hold, reset if reset and reset > now else 0)
        if held or r: return (False, f"held until {iso_ts(r)}") if r else (True, "held with unknown or past reset")
        row = _usage_row(root, gw, ("monthly", "session"))
        if row is None: return True, f"no good {gw} row"
        ts, vals = row; age = now - ts
        if age < -300: return True, f"{gw} row in the future"
        if boost_line(L, now):
            high = vals["session"] >= 0.60 or vals["monthly"] >= 0.80
            return age >= (2 if high else 6) * 3600, f"Ultra Fast on; last row {age / 3600:.1f}h old" + (" (high use)" if high else "")
        return age >= 3600, f"boost ended; last row {age / 3600:.1f}h old"
    try: q = lane_quota(cfg, lane, root, now)
    except Exception: return True, "bad meter data"
    spent = q.get("source") != "operator" and q.get("used") is not None and q["used"] >= 0.98
    row, resets, wins = _usage_row(root, gw), [], q.get("windows") or []
    for k, v in (row[1].items() if row else ()):
        w = next((x for x in quota_windows(L, lane) if x["kind"] == _kind_from_label(k)), None)
        if w and k != "balance" and v >= 0.98 and reading_reset(w, row[0]) > now:
            spent = True; resets.append(reading_reset(w, row[0]))
    held = bool(q.get("held") or hold or held)
    if spent:
        resets += [reset] if reset and reset > now else []
        resets += [w["reset_at"] for w in wins if w.get("used_pct") is not None and (w.get("reset_at") or 0) > now and (not q.get("binding") or w.get("kind") == q["binding"][0])]
    if held:
        resets += [hold or (reset if reset and reset > now else 0)]
        if not any(resets) and q.get("held"):
            resets += [min((w["reset_at"] for w in wins if (w.get("reset_at") or 0) > now), default=0)]
    if spent or held:
        r = max((x for x in resets if x and x > now), default=0); state = "spent" if spent else "held"
        return (False, f"{state} until {iso_ts(r)}") if r else (True, f"{state} with unknown or past reset")
    return True, "read due"

NO_API_URLS = {   # gateway -> where a person reads the quota
    "opendesign": ("https://open-design.ai/cloud/dashboard", "Cloud Console -> Plan & balance / Usage (5h + 7d windows)"),
    "devin": ("https://app.devin.ai/settings/usage", "Settings > Usage & limits (daily + weekly; no 5h window on Pro)"),
}

def no_api_lanes(root, cfg=None):
    """[(lane, url, note)] from NO_API.md, else the lanes of cfg whose provider has no quota API (read its page in a browser)."""
    try: text = (pathlib.Path(root or ".") / "NO_API.md").read_text()
    except OSError: text = ""
    out = []
    for line in text.splitlines():
        c = [x.strip() for x in line.strip().strip("|").split("|")]
        if len(c) >= 2 and c[0] and c[0].lower() not in ("lane", "---") and "://" in c[1]:
            out.append((c[0], c[1], c[2] if len(c) > 2 else ""))
    return out or [(lane, *NO_API_URLS[L["gateway"]]) for lane, L in ((cfg or _load()).get("lanes") or {}).items() if L.get("gateway") in NO_API_URLS]

def _report_rows(root, lanes, now):
    """Newest QUOTA_CHROME report mapped to configured lanes: (file, [(lane, row)])."""
    has = bool(_paths.quota_reports(root))   # no report, no add-on code: core picks read quota too
    f, rows = _providers().quota_report_rows(root, now) if _providers and has else (None, [])
    provider = {}
    if rows:
        for ln, L in lanes.items(): provider.setdefault(_providers().provider_name(L), ln)
        provider = sorted(provider.items(), key=lambda kv: -len(kv[0]))
    out = []
    for row in rows:
        label = (row.get("provider") or "").lower()
        lane = next((ln for token, ln in provider if token and token in label), None)
        if lane in lanes: out.append((lane, row))
    return f, out


def store_quota_chrome(root, lanes, now=None):
    """Store the newest browser report's quota readings into the telemetry meter table (idempotent)."""
    root = pathlib.Path(root); now = _now(now)
    f, rows = _report_rows(root, lanes, now) if lanes else (None, [])
    if not rows: return 0
    try:
        with contextlib.closing(sqlite3.connect(root / _db)) as con:
            for lane, row in rows:
                rd = row.get("read_at")
                if rd is None:
                    try: rd = f.stat().st_mtime
                    except OSError: rd = now
                ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(rd))
                wins = dict(row.get("windows") or {})
                if not wins and row.get("bare_pct") is not None: wins = {"monthly": {"pct": row["bare_pct"]}}
                for kind, w in wins.items():
                    try: pct = float(w["pct"])
                    except (KeyError, TypeError, ValueError): continue
                    con.execute("INSERT OR IGNORE INTO meter (ts,lane,window,used_frac,remaining,spend) VALUES (?,?,?,?,?,NULL)", (ts, lane, kind, round(pct / 100, 6), round(max(0.0, 1 - pct / 100), 6)))
            con.commit()
    except sqlite3.Error: pass
    return 0

def quota_chrome_readings(root, R, now=None):
    """Fallback meter readings from the newest reports/QUOTA_CHROME_*.md: {lane: {vals, resets, at, source, url, read, raw}}."""
    root = pathlib.Path(root); now = _now(now)
    f, rows = _report_rows(root, R.get("lanes") or {}, now)
    if not rows: return {}
    try: at = f.stat().st_mtime
    except OSError: return {}
    out = {}
    for lane, row in rows:
        wins = row.get("windows") or {}
        vals = {k: w["pct"] for k, w in wins.items() if w.get("pct") is not None}
        resets = {k: w["reset"] for k, w in wins.items() if w.get("reset")}
        if vals or resets:
            out[lane] = {"vals": vals, "resets": resets, "at": at, "source": f.name, "url": row.get("url", ""), "read": row.get("read", ""), "raw": row}
    return out

def offpeak_backlog(conf, holds, now):
    """Lanes with backlog_offpeak in a cheap window (price_mult < 1) and not held: the tick tops their queue up."""
    return [k for k, l in conf["lanes"].items() if l.get("backlog_offpeak") and window_of(l, now)["price_mult"] < 1 and not _lane_held(holds, k, l, now)]

def _now(now=None):
    return time.time() if now is None else now


def _parse_pct(v):
    if isinstance(v, (int, float)): return float(v)
    s = str(v).strip().strip("\"',;()")
    if not s: return None
    try: return float(s.rstrip("%"))
    except ValueError: return None

def _atom(value, now):
    """Epoch seconds from a numeric value or time token, or None."""
    if isinstance(value, (int, float)): return float(value)
    return _ts(str(value), now, True)

def _table(key, cfg=None):
    """A default table merged with the config's entries, so config adds or replaces rows."""
    default = settings.SETTINGS[key][0]
    value = settings.get(key, cfg)
    return {**default, **value} if isinstance(value, dict) else default

def _lane_aliases(cfg):
    """{token: lane} for METERS.md line heads and QUOTA_CHROME provider cells."""
    lanes = cfg.get("lanes") or {}
    pairs = [(str(x or "").strip().lower(), name) for name, L in lanes.items()
             for x in (name, L.get("gateway"), str(L.get("model") or "").split("/")[0])]
    aliases = {token: name for token, name in pairs if token}
    for words, gateway in _table("quota.lane_aliases", cfg).items():
        gateway = str(gateway).lower()
        aliases[str(words).strip().lower()] = next((n for n, L in lanes.items() if str(L.get("gateway", "")).lower() == gateway), aliases.get(gateway, ""))
    aliases.update({name.strip().lower(): name for name in lanes})  # Explicit lane names outrank shared gateways and model prefixes.
    return {k: v for k, v in aliases.items() if k and v}

def _quota_source_key(root, cfg):
    def mt(p):
        try: s = p.stat(); return s.st_mtime_ns, s.st_size   # two writes can share one clock tick
        except OSError: return None
    def mt_sec(p):
        # the telemetry db and its write log change on nearly every write, so keying on the raw ns stamp defeated the cache;
        # whole seconds still turn any row update into a miss at the next call, never later than a second after it
        try: s = p.stat(); return int(s.st_mtime)
        except OSError: return None
    reps = tuple(sorted((p.name, mt(p)) for p in _paths.quota_reports(root)))
    return (str(root), mt(root / "METERS.md"),
            mt(root / "meters.json"), mt(root / "POOL_USAGE.tsv"), mt(root / "pauses.json"),
            mt_sec(root / _db), mt_sec(root / (_db + "-wal")), reps, repr(cfg.get("lanes")), repr(cfg.get("quota")))

_QUOTA_CACHE = {}

def quota_readings(root, cfg, now=None):
    """{lane: rec} every labelled quota window with its newest valid reading.
    rec = {"windows": [{kind, pct, reset, read_at, source, reset_named}], "binding": (kind, pct) or None,
    "read_at": epoch, "held": bool}; a lane with no valid reading or a free lane is absent. Sources: telemetry meter
    table, METERS.md go/devin/operator lines, meters.json operator/reset rows, newest reports/QUOTA_CHROME_*.md rows, POOL_USAGE.tsv
    live meter rows. An operator reading of a window holds against a newer, looser
    reading for GO_STALE_S, never against a newer, tighter one; an undated line or one past its reset is dropped; binding = highest used %."""
    root = pathlib.Path(root); now = _now(now)
    src_key = _quota_source_key(root, cfg); hit = _QUOTA_CACHE.get(str(root))
    if hit and hit[0] == src_key and 0 <= now - hit[1] < 10: return hit[2]
    lanes = cfg.get("lanes") or {}; aliases = _lane_aliases(cfg)
    wins_of = {n: quota_windows(L, n) for n, L in lanes.items()}
    reads = []   # (lane, kind, pct, at, reset, source, held, named, operator)

    def add(lane, kind, pct, at, reset, source, held=False, named=None, op=False):
        if lane not in lanes or pct is None or at is None or is_free_lane(lanes[lane], lane): return
        if reset is not None:
            r = _atom(reset, at)
            reset = r if r is not None and abs(r - at) <= QUOTA_WIN_S.get(kind or "", 86400) + 86400 else None
        named = bool(named and reset is not None) if named is not None else reset is not None
        reads.append((lane, kind, float(pct), float(at), reset, source, bool(held), named, bool(op)))

    p = root / _db
    if p.exists():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{p}?mode=ro", uri=True)) as con:
                rows = con.execute("SELECT ts, lane, window, used_frac FROM meter").fetchall()
        except sqlite3.Error: rows = []
        for ts, lane, win, frac in rows:
            add(lane, _kind_from_label(win) or str(win or "window"), frac * 100.0 if frac is not None else None, _ts(ts, now) or now, None, "meter")
    try: mtext = (root / "METERS.md").read_text(errors="replace")
    except OSError: mtext = ""
    _pr = _providers() if _providers else None
    for line in mtext.splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#") or (lane := aliases.get(parts[0].lower())) is None: continue
        m = go_meter(None, now, text=line) if parts[0].lower() == "go" else meter_line(line, now)
        if m and m.get("dated"):
            for k, v in (m.get("used") or {}).items():
                if kind := _kind_from_label(k) or _norm_kind(k):
                    add(lane, kind, v, m.get("at"), (m.get("resets") or {}).get(k), "METERS.md", m.get("held"))
    def pct_of(v):
        x = v.get("used_pct", v.get("pct"))
        if x is None and "used" in v:
            x = float(v["used"]); x = x * 100.0 if x <= 1.0 else x
        return x
    for lane, rec in read_meter_state(root).items():
        if lane not in lanes or not isinstance(rec, dict) or rec.get("source") not in ("operator", "reset"): continue
        raw = rec.get("at", rec.get("ts")); at = _atom(raw, now) if raw else None
        at, held, src, wins = now if at is None else at, bool(rec.get("held")), rec["source"], rec.get("windows")
        if isinstance(wins, dict) and wins:
            items = wins.items()
        elif isinstance(wins, list) and wins:
            items = ((v.get("kind"), v) for v in wins if isinstance(v, dict))
        else:
            pct = pct_of(rec); items = (); reset_at = rec.get("reset_at")
            if pct is not None:
                for w in wins_of.get(lane, []): add(lane, w["kind"], pct, at, reset_at, src, held, named=False, op=True)
        for k, v in items:
            if wk := _norm_kind(k) or _kind_from_label(k):
                pct, reset = (pct_of(v), v.get("reset_at", v.get("reset"))) if isinstance(v, dict) else (_parse_pct(v), None)
                add(lane, wk, pct, at, reset, src, held, named=False, op=True)
    f, rows = _report_rows(root, lanes, now)
    for lane, row in rows:
        at = row.get("read_at")
        if at is None:
            day = dt.datetime.fromtimestamp(now, dt.timezone.utc)
            when = (_pr.parse_day(row.get("read") or "", day) if row.get("read") else None) or (_pr.parse_day(f.name, day) if f else None)
            if when is None: continue
            at = when.timestamp()
        rwins = row.get("windows") or {}
        for kind, w in rwins.items():
            if w.get("pct") is not None: add(lane, kind, w["pct"], at, w.get("reset") if w.get("named") else None, "QUOTA_CHROME", named=bool(w.get("named")))
        if not rwins and row.get("bare_pct") is not None:
            kinds = [w["kind"] for w in wins_of.get(lane, [])] or ["monthly"]
            add(lane, kinds[0], row["bare_pct"], at, None, "QUOTA_CHROME")
    by_gw = {L.get("gateway"): n for n, L in lanes.items()}
    try: usage = (root / "POOL_USAGE.tsv").read_text(errors="replace").splitlines()
    except OSError: usage = []
    for line in usage:
        p = line.split()
        if len(p) < 4 or not p[0].isdigit() or p[1] not in by_gw: continue
        lane, ts, vals = by_gw[p[1]], float(p[0]), _usage_vals(p[3:])
        if vals is None or not _fresh_usage(lane, lanes.get(lane) or {}, root, ts, vals, now): continue
        for k, v in vals.items():
            if kind := _kind_from_label(k): add(lane, kind, v * 100.0, ts, None, "POOL_USAGE")
    best = {}
    for seq, (lane, kind, pct, at, reset, source, held, named, op) in enumerate(reads):
        w = next((x for x in wins_of.get(lane, []) if x.get("kind") == kind), None)
        fixed_known = w is not None and _parse_resets(w.get("resets"), kind)["mode"] == "fixed"
        r = reset if reset is not None else reading_reset(w or {"kind": kind, "resets": "rolling" if kind == "5h" else "fixed"}, at)
        if r is None or now >= r: continue
        win = {"kind": kind, "pct": pct, "reset": r, "read_at": at, "source": source, "reset_named": bool(named or fixed_known)}
        key = (lane, kind, op); cur = best.get(key)
        if cur is None or (at, seq) > (cur[2], cur[3]): best[key] = (win, held, at, seq)
    for lane, kind in {k[:2] for k in best}:
        said, read = best.pop((lane, kind, True), None), best.pop((lane, kind, False), None)
        if said and read and read[2] > said[2] and (read[0]["pct"] >= said[0]["pct"] or read[2] - said[2] > GO_STALE_S): said = None
        best[(lane, kind)] = said or read
    out = {}
    for lane, ws in wins_of.items():
        order = [w["kind"] for w in ws]
        ordered = sorted((v for k, v in best.items() if k[0] == lane), key=lambda t: order.index(t[0]["kind"]) if t[0]["kind"] in order else 99)
        if not ordered: continue
        windows = [t[0] for t in ordered]
        bind = max(windows, key=lambda x: x["pct"])
        out[lane] = {"windows": windows, "binding": (bind["kind"], bind["pct"]), "read_at": max(t[2] for t in ordered), "held": any(t[1] for t in ordered)}
    _QUOTA_CACHE[str(root)] = (src_key, now, out)
    return out

def read_meter_state(root):
    try: d = json.loads((pathlib.Path(root) / "meters.json").read_text())
    except (OSError, ValueError, TypeError): return {}
    return d if isinstance(d, dict) else {}

def write_meter_state(root, data):
    root = pathlib.Path(root); root.mkdir(parents=True, exist_ok=True)
    p = root / "meters.json"; tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n"); tmp.replace(p)

def save_lane_reading(root, lane, rec):
    d = read_meter_state(root); d[lane] = rec; write_meter_state(root, d)

def _cached_readings(root, cfg, now):
    """quota_readings() within its 10 s window without calling into it again: one shared reading per window."""
    root = pathlib.Path(root); now = _now(now)
    src_key = _quota_source_key(root, cfg); hit = _QUOTA_CACHE.get(str(root))
    if hit and hit[0] == src_key and 0 <= now - hit[1] < 10: return hit[2]
    return quota_readings(root, cfg, now)


def lane_quota(R, lane, root=None, now=None):
    """Detailed quota state for one lane from real in-window readings only: windows with used %, reset, read age,
    binding window headline, meter age, next reset, source, target and ratio used/target. No reading: used None."""
    root = pathlib.Path(root or "."); now = _now(now)
    L = (R.get("lanes") or {}).get(lane, {})
    kind, target, wins = lane_kind(L, lane), quota_target(R, lane), quota_windows(L, lane)
    rec = _cached_readings(root, R, now).get(lane)
    win_details, used_pct, bind_kind, at, src, held = [], None, None, None, None, False
    if rec:
        bind_kind, used_pct = rec["binding"]; at, held = rec["read_at"], rec["held"]
        src = next((w["source"] for w in rec["windows"] if w["kind"] == bind_kind), "meter")
        by_kind = {w["kind"]: w for w in rec["windows"]}
        def detail(k, w, r, shown, resets):
            return {"kind": k, "resets": shown, "used_pct": r["pct"] if r else None,
                    "reset_at": r["reset"] if r else reading_reset(w, now), "reset_named": bool(r and r.get("reset_named")),
                    "resetting": _parse_resets(resets, k)["mode"]}
        win_details = [detail(w["kind"], w, by_kind.get(w["kind"]), str(w.get("resets")), w.get("resets")) for w in wins]
        extra = {x["kind"] for x in wins}
        win_details += [detail(w["kind"], None, w, "", "rolling" if w["kind"] == "5h" else "fixed") for w in rec["windows"] if w["kind"] not in extra]
    used = (used_pct / 100.0) if used_pct is not None else None
    future = [d["reset_at"] for d in win_details if d["reset_at"] and d["reset_at"] > now]
    return {"lane": lane, "kind": kind, "windows": win_details, "used": used, "used_pct": used_pct,
            "binding": (bind_kind, used_pct) if bind_kind else None,
            "meter_used": used, "source": src or "none", "at": at, "age_s": (now - at) if at else None,
            "next_reset": min(future) if future else None, "target": target, "target_pct": target * 100.0,
            "ratio": (used / target) if (used is not None and target > 0) else None, "held": held}


def quota_window_cell(q):
    """Per-lane labelled windows, binding headline first: 'omp week 91% resets 12-27 19:49Z | 5h 7% | read 3m ago'."""
    parts = []
    bind = max((w for w in q["windows"] if w["used_pct"] is not None), key=lambda w: w["used_pct"], default=None)
    order = [bind] + [w for w in q["windows"] if w is not bind and w["used_pct"] is not None] if bind else []
    for w in order:
        cell = f"{w['kind']} {w['used_pct']:.0f}%"
        if w.get("reset_named") and w.get("reset_at"): cell += f" resets {iso_ts(w['reset_at'])}"
        parts.append(cell)
    age = q.get("age_s")
    age_s = "-" if age is None else (f"{age / 3600:.1f}h" if age >= 3600 else f"{age / 60:.0f}m")
    head = " | ".join(parts) if parts else "no reading"
    return f"{head} | read {age_s} ago" if parts else head

def _hand_reading(root, lane, now):
    """Cell fields for a reading entered by hand on a lane with no meter (no window to file it under), shown for one day; display only."""
    rec = read_meter_state(root or ".").get(lane)
    if not isinstance(rec, dict) or rec.get("source") != "operator" or rec.get("windows"): return None
    at, pct = rec.get("at"), rec.get("used_pct")
    if at is None or pct is None or now >= reading_reset({"kind": "daily", "resets": "rolling"}, at): return None
    return {"windows": [{"kind": "daily", "used_pct": pct}], "used_pct": pct, "age_s": now - at, "source": "operator"}

def _zero_tune(root, lane, now):
    """(epoch, reason) of the newest POOL_TUNE.tsv row that set this lane's cap to 0, else None."""
    try: rows = (pathlib.Path(root or ".") / "POOL_TUNE.tsv").read_text(errors="replace").splitlines()
    except OSError: return None
    best = None
    for l in rows:
        c = l.split("\t")
        if len(c) < 5 or c[1] != lane: continue
        try: new = float(c[3])
        except ValueError: continue
        if new: continue
        t = _ts(c[0], now)
        if t is None: continue
        if best is None or t > best[0]: best = (t, c[4])
    return best

def quota_pulse_lines(R, root=None, now=None):
    """Per-lane pulse rows: windows, used%, target, next reset, meter age and source."""
    now = _now(now); rows = []
    for lane in (R.get("lanes") or {}):
        q = lane_quota(R, lane, root, now)
        q["target_pct"] = q["target_pct"] if q["kind"] == "flat" else None
        if q["used_pct"] is None and (said := _hand_reading(root, lane, now)): q.update(said)
        rows.append(q)
    target = quota_target(R)
    lines = [f"quota target {target * 100:.0f}%"]
    for q in rows:
        tp = f" target {q['target_pct']:.0f}%" if q.get("target_pct") is not None else ""
        lines.append(f"{q['lane']:12} {quota_window_cell(q)}{tp} ({q['source']})")
    for lane, url, note in no_api_lanes(root, R):
        if lane in (R.get("lanes") or {}): lines.append(f"no API: {lane} read {url} in Chrome ({note})")
    plan, other = [], []
    for lane, v in (R.get("lanes") or {}).items():
        b = (R.get("bounds") or {}).get(lane) or []
        if (v.get("cap") or 0) and not (b and not any(b)): continue   # running lanes stay unlisted
        hit = _zero_tune(root, lane, now)
        age = "since ?" if hit is None else f"{int((now - hit[0]) // 86400)}d"
        (plan if float(v.get("plan_usd") or 0) > 0 else other).append((lane, age, hit))
    for lane, age, hit in plan:
        lines.append(f"PLAN OFF: {lane} {age} ({hit[1]})" if hit else f"PLAN OFF: {lane} since ?")
    if other:
        lines.append("off: " + ", ".join(f"{lane} {a}" for lane, a, _ in other))
    return lines

def write_operator_meter(root, R, lane, value, now=None):
    """swarm meter LANE reset|used=NN: persist an operator reading/override; reset clears holds and starts for the lane."""
    root = pathlib.Path(root); now = _now(now)
    L = (R.get("lanes") or {}).get(lane, {}); wins = quota_windows(L, lane)
    w_resets = {w["kind"]: reading_reset(w, now) for w in wins}
    if value == "reset":
        pct, src = 0.0, "reset"
        try:
            p = root / "pauses.json"; d = json.loads(p.read_text()) if p.exists() else {}
            for k in {L.get("gateway"), lane} - {None, ""}:
                for key in ("holds", "starts", "causes"):
                    if isinstance(d.get(key), dict): d[key].pop(k, None)
            tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(d)); tmp.replace(p)
        except (OSError, ValueError, AttributeError): pass
    elif str(value).startswith("used="):
        try: pct = float(str(value).split("=", 1)[1].rstrip("%"))
        except ValueError: raise ValueError(f"used=NN needs a number, got {value!r}")
        src = "operator"
    else:
        raise ValueError("use reset or used=NN")
    rec = {"source": src, "used_pct": pct, "at": now, "reset_at": min(w_resets.values()) if w_resets else None,
           "windows": {k: {"used_pct": pct, "reset_at": v} for k, v in w_resets.items()}}
    save_lane_reading(root, lane, rec)
    return rec

def operator_meter(root, conf, lane, action):
    """`swarm meter LANE reset | used=NN`: record the operator's reading and return the line to print."""
    if lane not in conf["lanes"]: sys.exit(f"meter: unknown lane {lane!r}")
    if action is None: sys.exit("meter: action must be reset or used=NN")
    try: write_operator_meter(root, conf, lane, action)
    except ValueError as e: sys.exit(f"meter: {e}")
    wins = _quota.lane_windows(lane, conf["lanes"][lane])
    if action == "reset":
        vals, extra = {w["kind"]: 0 for w in wins}, " (operator reset)"
        if marker := tools.of(conf["lanes"][lane]).quota_marker(conf["lanes"][lane], ""): (pathlib.Path(root) / marker).unlink(missing_ok=True)
    else:
        if not (mm := re.fullmatch(r"used=(\d+(?:\.\d+)?)", action)): sys.exit("meter: action must be reset or used=NN")
        vals, extra = {("daily" if any(w["kind"] == "daily" for w in wins) else wins[0]["kind"]): float(mm[1])}, " (operator read)"
    _quota.write_meter_line(root, lane, vals, note=extra, replace=False)
    if action == "reset": return f"{lane} meter reset; windows {', '.join(w['kind'] for w in wins) or '-'}; block cleared"
    return f"{lane} meter set: " + " ".join(f"{k}={v:g}" for k, v in vals.items()) + extra


# --- Hourly plan-lane API probes -> METERS.md / NO_API.md ---
PROBE_SLEEP = 1.5
class Stopped(Exception): pass
def _probe_key(path): return _secrets.file_value(pathlib.Path(os.path.expanduser(path)).read_text())
def _probe_get(url, key, opener=urllib.request.urlopen, timeout=20):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key, "User-Agent": "swarm-quota-probe", "Accept": "application/json"})
    try: r = opener(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429): raise Stopped(f"HTTP {e.code} at {url.split('?')[0]}")
        raise
    return r if isinstance(r, dict) else json.load(r)
def _probe_ts(v, now):
    if v is None: return None
    try:
        if float(v) > 10 ** 11: v = float(v) / 1000
    except (TypeError, ValueError): pass
    return _ts(v, now, True)
def _dig(d, path):
    for k in path.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    return d
PROBES = settings.SETTINGS["quota.probes"][0]
def _probes(cfg=None):
    return _table("quota.probes", cfg)
def probe_name(L, cfg=None):
    """Which configured probe reads this lane's quota: its `meter`, else its gateway; empty when neither names one."""
    name = settings.lane(L, "meter") or L.get("gateway")
    return name if name in _probes(cfg) else ""
def _probe_reply(name, b, now, cfg=None):
    _, wins, extra = _probes(cfg)[name]
    vals, resets = {}, {}
    for kind, path, uk, ck, rk, scale, need_cap in wins:
        o = _dig(b, path)
        if o is None and path.startswith("usage."): o = _dig(b, path[6:])
        if not isinstance(o, dict):
            if path != "token_pass.window" or o is None: continue
            o = {}
        if (not o and extra == "cc") or (need_cap and (o.get(uk) is None or float(o.get(ck) or 0) <= 0)): continue
        u = float(o.get(uk) or 0)
        vals[kind] = (100 if scale < 0 else 0) + scale * (u / max(1e-9, float(o.get(ck) or 1)) if ck else u)
        resets[kind] = _probe_ts(o.get(rk), now)
    if extra == "balance": return vals, resets, {"balance": f"{float(b.get('balance_usd') or 0):.2f}USD"}, False
    if extra == "vercel": tp = b.get("token_pass") or {}; return vals, {**resets, "monthly": resets.get("monthly")}, {"balance": f"{b.get('balance')}USD", "total_used": f"{b.get('total_used')}USD", "granted": tp.get("granted"), "remaining": tp.get("remaining")}, False
    if extra == "plan": return vals, resets, {"plan": str((b.get("plan") or {}).get("name") or "n/a")}, False
    if extra == "go": return vals, resets, {"plan": "go"}, False
    c = b.get("credits") or {}
    return vals, resets, {"credits": f"{sum(float(c.get(k) or 0) for k in ('monthlyCredits', 'purchasedCredits', 'freeCredits')):.2f}USD"}, any(bool(((b.get("windowLimits") or {}).get(k) or {}).get("exceeded")) for k in ("fiveHour", "weekly"))
def _probe_lane(name, key, opener, cache, now, cfg=None):
    url = _probes(cfg)[name][0]
    if (url, key) not in cache: cache[url, key] = _probe_get(url, key, opener)   # two accounts of one provider give two answers
    return _probe_reply(name, cache[url, key], now, cfg)
def _probe_last(root, lane, now):
    try: lines = (root / "METERS.md").read_text().splitlines()
    except OSError: return None
    for line in reversed(lines):
        if line.split(None, 1)[:1] == [lane] and (m := meter_line(line, now)): return m
    return None
def probe_due(root, lane, L, now):
    """Read again once a window has reset, and in any case every recheck period: waiting for a far reset left readings days old."""
    m = _probe_last(root, lane, now)
    if not m or not m.get("dated") or m.get("at") is None: return True
    if any(t and now >= t for t in (m.get("resets") or {}).values()): return True
    return now - m["at"] >= _quota.recheck_s(_quota.lane_windows(lane, L), now)
def write_no_api(root, cfg):
    root = pathlib.Path(root); lanes = cfg.get("lanes") or {}
    rows = [f"| {lane} | {url} | {note} |" for gateway, (url, note) in NO_API_URLS.items() for lane, L in lanes.items() if L.get("gateway") == gateway]
    if not rows: return
    text = "# Lanes with no quota API — read these in Chrome\n\n| lane | url | what to read |\n|---|---|---|\n" + "\n".join(rows) + "\n"
    p = root / "NO_API.md"; root.mkdir(parents=True, exist_ok=True)
    if not p.exists() or p.read_text() != text:
        tmp = p.with_suffix(".tmp"); tmp.write_text(text); tmp.replace(p)
def probe_all(root=None, cfg=None, now=None, opener=urllib.request.urlopen, sleep=time.sleep, force=False, append=False):
    root = pathlib.Path(_paths.ROOT if root is None else root); cfg = cfg or _load(); lanes = cfg.get("lanes") or {}
    now = _now(now); cache, done, stopped = {}, [], {}; probes = _probes(cfg)
    for lane in sorted(lanes):
        L = lanes[lane]; name = probe_name(L, cfg)
        if not name and L.get("gateway") in NO_API_URLS:
            rec = quota_chrome_readings(root, cfg, now).get(lane)
            if rec and rec.get("vals") and now - rec["at"] <= 86400:
                last = _probe_last(root, lane, now)
                if last and last.get("at") is not None and last["at"] >= rec["at"] - 60: continue
                _quota.write_meter_line(root, lane, rec["vals"], rec["resets"], now, at=rec["at"], replace=not append, note=f" (QUOTA_CHROME {rec['source']})")
                done.append(lane)
            continue
        if not name or (not force and not probe_due(root, lane, L, now)): continue
        host = probes[name][0].split("/")[2]
        if host in stopped: done.append(f"{lane}:stopped"); continue   # it refused this round's call: no second one, but other providers are read
        keypath = L.get("key") or (str(_config.site_path("opencode_key") or "") if L.get("gateway") == "go" else "")   # OpenCode's own provider: one key for all its gateways
        if not keypath: continue
        try: vals, resets, extra, held = _probe_lane(name, _probe_key(keypath), opener, cache, now, cfg)
        except Stopped as e: stopped[host] = str(e); done.append(f"{lane}:stopped"); continue
        except Exception as e: done.append(f"{lane}:{type(e).__name__}"); continue
        if vals or extra: _quota.write_meter_line(root, lane, vals, resets, now, extra, held, replace=not append); done.append(lane)
        sleep(PROBE_SLEEP)
    store_quota_chrome(root, cfg.get("lanes") or {}, now)
    write_no_api(root, cfg)
    return ", ".join(done) + (f"; stopped on {', '.join(stopped.values())}" if stopped else "") or "up to date"
def probe_run(root=None, cfg=None, now=None, dry=False): return "dry: would probe quota" if dry else probe_all(root, cfg, now)

CHROME_SESSION = "chrome-op-1221"

def chrome_pages(root, cfg):
    """[(lane, url, note)] for lanes whose usage is only on a signed-in page: no-API lanes and browser-meter lanes."""
    root = pathlib.Path(root); lanes = cfg.get("lanes") or {}; out, seen = [], set()
    for lane, url, note in no_api_lanes(root, cfg):
        if lane in lanes and lane not in seen: out.append((lane, url, note)); seen.add(lane)
    for lane in settings.lanes_with("meter", cfg, "browser"):
        if lane not in seen: out.append((lane, "https://nexus.fireworks.ai/", "Fireworks plan usage (monthly and session %)")); seen.add(lane)
    return out

def chrome_request(root, cfg, now=None, send=None):
    """Send chrome-op one read-only request for the signed-in-page lanes; returns a one-line receipt ("" when none)."""
    pages = chrome_pages(root, cfg)
    if not pages: return ""
    day = time.strftime("%Y-%m-%d", time.gmtime(_now(now)))
    rows = "; ".join(f"{lane}: {url} ({note})" for lane, url, note in pages)
    msg = ("Read-only quota check for the signed-in pages below. Navigate and read only: no clicks, forms, typing, or sign-in; stop at a login form. "
           f"Pages: {rows}. Read each page once and write reports/QUOTA_CHROME_{day}.md as a table with columns "
           "| Provider | Plan | 5h/daily | Weekly | Monthly | Read |, then report the numbers with their read time.")
    crss = settings.session_cli(cfg)
    if send is None:
        if not crss: return "chrome: no session cli"
        send = lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=60)
    try:
        send([crss or "crss", "send", CHROME_SESSION, msg])
    except Exception as e:
        return f"chrome: send failed: {type(e).__name__}"
    return f"chrome: requested {len(pages)} page(s) from {CHROME_SESSION}"

def quota_snapshot(root=None, cfg=None, now=None, opener=urllib.request.urlopen, sleep=time.sleep, send=None, chrome=True):
    """Timer duty: force-read every API lane, append its dated reading, and send Chrome one read-only request for page-only lanes."""
    root = pathlib.Path(_paths.ROOT if root is None else root); cfg = cfg or _load(); now = _now(now)
    got = probe_all(root, cfg, now=now, opener=opener, sleep=sleep, force=True, append=True)
    asked = chrome_request(root, cfg, now=now, send=send) if chrome else ""
    return got + ("; " + asked if asked else "")


def apply_ultrafast(name, d, now=None):
    """Set the lane's boost from a meter read when active and valid; return the end ISO only when a new window starts."""
    try:
        now = time.time() if now is None else now
        model, end = d.get("ultrafastModel"), d.get("ultrafast_end")
        source = d.get("ultrafast_source")
        source = source.strip().lower() if isinstance(source, str) else ""
        if source not in ("free", "drop", "daily_drop", "scheduled_drop"): return None
        if not d.get("ultrafast_active") or not isinstance(model, str) or not model.startswith("accounts/fireworks/routers/") or not isinstance(end, str): return None
        e = _ts(end, now, True)
        if e is None or not 0 < e - now <= 48 * 3600: return None
        new = []
        def mut(r):
            lane = (r.get("lanes") or {}).get(name)
            if isinstance(lane, dict):
                if not settings.lane(lane, "auto_boost"): return
                if (gone := lane.get("boost_cleared") or {}).get("until") == end: return   # errors cleared this window's boost: wait for the next one
                lane.pop("boost_cleared", None)
                old = lane.get("boost") if isinstance(lane.get("boost"), dict) else gone
                if not boost_line(lane, now) or old.get("model") != model or old.get("until") != end: new.append(end)
                lane["boost"] = {**old, "model": model, "until": end, "cap": old.get("cap", 1)}
        _config.save_routing(mut)
        return new[0] if new else None
    except Exception: return None
FW_PROMPT = ("Read-only. Load tools in ONE ToolSearch: select:mcp__claude-in-chrome__tabs_context_mcp,navigate,tabs_create_mcp,tabs_close_mcp,javascript_tool,list_connected_browsers,select_browser. "
 "Run tabs_context_mcp without createIfEmpty first; createIfEmpty:true only if no group; ONE tab; never type credentials; stop at a login form; change nothing. "
 "Navigate to https://nexus.fireworks.ai/ then javascript_tool: const t=await (await fetch('/',{credentials:'include'})).text(); "
 "const m=t.match(/planUsage[^]{0,400}/); return the numbers monthly.usedPercent, monthly.resetsAtMs, session.usedPercent, session.resetsAtMs found in that text (the RSC payload escapes quotes). "
 "In the same text find the escaped-quote snapshot with \"status\":{\"active\":<bool>,\"windowStartTime\":\"...\",\"windowEndTime\":\"...\",...,\"activeWindow\":{\"source\":...}} and the \"ultrafastModels\" list whose entries have \"model\" and \"ultrafastModel\" (the router id). Return ultrafast_active = status.active, ultrafast_end = status.windowEndTime, ultrafast_source = activeWindow.source, and ultrafastModel = the ultrafastModel of the newest DeepSeek V4.1 Flash entry (highest version in model); use null when absent. "
 "If that text has no planUsage this browser is signed out: close your tab, then list_connected_browsers, select_browser the next one not tried yet, and repeat there; error only when every connected browser is signed out. Close your tab, then answer with ONE line of JSON only: {\"monthly\":<pct>,\"session\":<pct>,\"monthly_reset_ms\":<n>,\"session_reset_ms\":<n>,\"ultrafast_active\":<bool>,\"ultrafast_end\":\"<ISO or null>\",\"ultrafastModel\":\"<router id or null>\",\"ultrafast_source\":\"<activeWindow.source or null>\"} or {\"error\":\"...\"}.")


SIGNED_OUT = re.compile(r"(?i)\bsigned[ -]?out\b|\bsign[ -]?in\b|\blog ?in\b|\bnot logged in\b")


def parse_reply(stdout):
    """The one JSON object in the child's reply, or {'error': ...}; a signed-out dashboard is named as such, never a bare 'no json'."""
    m = re.findall(r"\{[^{}]*\}", stdout or "")
    if not m:
        return {"error": "signed out"} if SIGNED_OUT.search(stdout or "") else {"error": "no json"}
    try: d = json.loads(m[-1])
    except ValueError: return {"error": "bad json"}
    if not isinstance(d, dict): return {"error": "missing monthly/session"}
    if "error" in d: return {"error": "signed out"} if SIGNED_OUT.search(str(d["error"])) else d
    if "monthly" not in d or "session" not in d: return {"error": "missing monthly/session"}
    if d["session"] is None: d["session"] = 0   # no open session window
    bad = {}
    for k in ("monthly", "session"):
        v = d[k]
        try:
            if isinstance(v, str) and v.strip().endswith("%"): v = v.strip()[:-1]
            f = float(v)
            if not 0 <= f <= 100: raise ValueError   # NaN too
        except (TypeError, ValueError):
            bad[k] = d[k]
            continue
        d[k] = f
    return {"error": "bad numbers: " + " ".join(f"{k}={v!r}" for k, v in bad.items())} if bad else d


def append_row(root, d, now=None, gateway="fireworks"):
    now = time.time() if now is None else now
    with open(pathlib.Path(root) / "POOL_USAGE.tsv", "a") as fh:
        fh.write(f"{int(now)}\t{gateway}\t0\tmonthly={float(d['monthly'])/100:.4f} session={float(d['session'])/100:.4f}\n")


def refresh_fw_meters(root, d, now=None, lane="fireworks"):
    """Refresh the lane's METERS.md line from one dashboard read (monthly + session->daily windows),
    replacing the older lane lines so a stale suspend= reading cannot stand in for a real meter."""
    now = time.time() if now is None else now
    resets = {}
    for key, kind in (("monthly_reset_ms", "monthly"), ("session_reset_ms", "daily")):
        try:
            ms = float(d.get(key) or 0)
        except (TypeError, ValueError):
            ms = 0
        if ms > 0: resets[kind] = ms / 1000.0
    vals = {"monthly": float(d.get("monthly") or 0), "daily": float(d.get("session") or 0)}
    _quota.write_meter_line(root, lane, vals, resets, now, replace=True)


NO_BROWSER = re.compile(r"(?i)\bextension (?:is )?not connected\b|\bno (?:chrome )?(?:browsers?|extension)(?: is| are)? connected\b|\bno connected (?:chrome )?browsers?\b|\breturned no browsers\b")
FW_STALE_S = 24 * 3600


def handle_reply(stdout, root=None, now=None, lane="fireworks", gateway="fireworks"):
    """Parse one child reply; append exactly one POOL_USAGE row on success, nothing on error."""
    d = parse_reply(stdout)
    if NO_BROWSER.search(str(d.get("error") or "")): print(f"fw_meter skip: {d['error']}".replace("\n", " ")); return 0
    if d.get("error") == "no json":
        now = time.time() if now is None else now
        row = _usage_row(pathlib.Path(root or _paths.ROOT), gateway)
        if row is not None and now - row[0] <= FW_STALE_S:
            print(f"fw_meter skip: {d['error']}".replace("\n", " ")); return 0
    if "error" in d: print("fw_meter: signed out" if d["error"] == "signed out" else f"fw_meter: {d}"); return 1
    append_row(pathlib.Path(root or _paths.ROOT), d, now, gateway)
    refresh_fw_meters(pathlib.Path(root or _paths.ROOT), d, now, lane)
    if end := apply_ultrafast(lane, d, now): print(f"fw_meter Ultra Fast until {end}")
    print("fw_meter ok", d)
    return 0


def fw_meter(argv=None, run=None):
    """`swarm fw-meter [--root DIR]`: the plan meter of the lane with `meter: "browser"` -> POOL_USAGE.tsv. Off unless a lane asks for it:
    Fireworks shows these numbers only in its signed-in dashboard, so this starts a Claude session that opens the page in your own browser."""
    argv = argv or []
    root = pathlib.Path(argv[argv.index("--root") + 1]) if "--root" in argv and argv.index("--root") + 1 < len(argv) else _paths.ROOT
    cfg = _load(); lane = next(iter(settings.lanes_with("meter", cfg, "browser")), None)
    if not lane: print('fw_meter: no lane has "meter": "browser"'); return 1
    ok, why = due(lane, root, cfg)
    if not ok: print(f"fw_meter skip: {why}"); return 0
    run = run or (lambda: subprocess.run(["timeout", "400", "claude", "-p", "--chrome", *(x for flag, key in (("--permission-mode", "meter.browser_permission_mode"), ("--model", "meter.browser_model"))
                                                                                       if (v := settings.get(key, cfg)) for x in (flag, v))], input=FW_PROMPT, capture_output=True, text=True))
    return handle_reply(getattr(run(), "stdout", "") or "", root=root, lane=lane, gateway=cfg["lanes"][lane].get("gateway") or lane)


def _flyrouter_get(path, key):
    req = urllib.request.Request("https://api.flyrouter.ai" + path, headers={"Authorization": "Bearer " + key, "User-Agent": "swarm-client/1.0"})
    with urllib.request.urlopen(req, timeout=30) as f:
        return json.load(f)


def flyrouter_guard():
    """FlyRouter is used for its free model only: on any recorded charge, cap its lanes to 0 and send an alert."""
    lanes = {n: L for n, L in (_load().get("lanes") or {}).items() if L.get("gateway") == "flyrouter"}
    key = next((L["key"] for L in lanes.values() if L.get("key")), None)
    if not key: print('flyrouter_guard: no lane with gateway "flyrouter" and a key'); return 1
    try: used = float(_flyrouter_get("/v1/dashboard/billing/usage", _probe_key(key)).get("total_usage") or 0)
    except (OSError, ValueError) as e: print(f"flyrouter_guard: usage not read: {type(e).__name__}"); return 1
    if used <= 0:
        return 0
    changed = [False]
    def _cap(data):
        for name in lanes:
            if not data["lanes"][name].get("cap"): continue
            data["lanes"][name]["cap"] = 0
            data.setdefault("bounds", {})[name] = [0, 0]
            changed[0] = True
    _config.save_routing(_cap)
    if not changed[0]:
        return 0
    text = f"FlyRouter charged (usage {used}); its swarm lane is off."; print(text)
    if cmd := settings.alert_cmd("swarm", text):
        try: subprocess.run(cmd)
        except OSError: print(f"flyrouter_guard: notify program {cmd[0]} is not installed")
    return 1
