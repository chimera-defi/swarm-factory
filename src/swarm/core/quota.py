"""Quota windows, reset math, meter readings and target used fraction: pure rules, no config file or provider access."""
import calendar
import datetime as dt
import fcntl
import os
import pathlib
import re
import tempfile
import time

GO_WINS = ("rolling", "weekly", "monthly")
GO_STALE_S = 2 * 3600

# Quota windows per lane: a meter reading describes a window and is valid until that window resets.
# Defaults cover every lane; lanes may override with `windows: [{kind, resets}]` (or `quota_windows`).
QWINS = ("rolling", "5h", "daily", "weekly", "monthly")
QWIN_S = {"rolling": 5 * 3600, "5h": 18000, "daily": 86400, "weekly": 7 * 86400, "monthly": 30 * 86400}
_AT_RE = re.compile(r"(?<=\bat=)(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d(?::\d\d)?Z?)")
_wins = lambda *kinds: [{"kind": k, "resets": "rolling"} for k in kinds]
WINDOW_TABLE = {   # "rolling": the reset time is not known here; a reading that names its reset wins
    "devin": [{"kind": "daily", "resets": "09:00Z"}, *_wins("weekly")],
    "omp": _wins("5h", "weekly"),
    "commandcode": _wins("5h", "monthly"),
    "vercel": _wins("5h", "monthly"),
    "fireworks": _wins("daily"),
    "opendesign": _wins("5h", "weekly"),
    "go": _wins("rolling", "weekly", "monthly"),
    "godeepseek": _wins("rolling", "weekly", "monthly"),
    "prime": _wins("daily"),
    "primepaid": _wins("daily"),
}


def _now(now=None):
    return time.time() if now is None else now


def lane_windows(name="", lane=None):
    """Quota windows for a lane: explicit lane `windows`/`quota_windows` first, else a per-lane default, else from its reset."""
    lane = lane or {}
    raw = lane.get("quota_windows") or lane.get("windows")
    out = [{"kind": w["kind"], "resets": str(w.get("resets") or "rolling")}
           for w in (raw if isinstance(raw, list) else []) if isinstance(w, dict) and w.get("kind") in QWINS]
    if out: return out
    if name in WINDOW_TABLE: return [dict(w) for w in WINDOW_TABLE[name]]
    kind = str(lane.get("reset") or "").partition(":")[0]
    return [{"kind": "5h" if kind == "rolling" else kind if kind in ("daily", "weekly", "monthly") else "daily", "resets": "rolling"}]


def next_window_reset(win, now, read_at=None):
    """Epoch of the next reset of a quota window. rolling: read + the window length; fixed: next HH:MMZ / weekday / day-of-month."""
    kind = _norm_kind(win.get("kind")) or ("rolling" if win.get("kind") == "rolling" else "daily")
    spec = str(win.get("resets") or "rolling").strip()
    spec = spec[len("fixed"):].strip() if spec.lower().startswith("fixed") else spec
    if spec.lower().startswith("rolling") or not spec:
        return (read_at if read_at is not None else now) + QWIN_S.get(kind, 86400)
    fixed = ("weekly" if re.match(r"(mon|tue|wed|thu|fri|sat|sun)\s", spec, re.I) else "monthly" if re.match(r"\d{1,2}\s", spec)
             else "daily" if re.fullmatch(r"\d\d:\d\dZ?", spec) else None)   # the form says which: a daily window may reset "mon 00:00Z"
    if fixed: return _fixed_bounds(fixed, _parse_resets(spec, fixed), now)[1]
    e = _ts(spec, now, True)   # a full timestamp; None when unreadable, never an invented time
    return e + QWIN_S.get(kind, 86400) if e is not None and e <= now else e


def recheck_s(windows, now=None):
    """Seconds between meter reads: the shortest window, capped at 5 h; weekly-only lanes weekly, monthly-only monthly."""
    wins = list(windows or [])
    if not wins:
        return 5 * 3600
    kinds = {w.get("kind") for w in wins}
    dur = min(QWIN_S.get(w.get("kind"), 86400) for w in wins)
    if kinds <= {"weekly", "monthly"}:
        return dur
    return min(dur, 5 * 3600)


def _meter_fields(line, now, wins, split_re=r"[\s;]+", go_resets=False):
    vals, resets, at, dated = {}, {}, None, False
    for tok in re.split(split_re, line.replace("(held)", " ")):
        if "=" not in tok: continue
        k, v = tok.split("=", 1)
        k = k.lower().strip(":,;"); v = v.strip("(),;")
        if k in ("at", "ts", "time", "meter_at", "timestamp"):
            dated = bool(re.match(r"\d{4}-\d\d-\d\d", v.strip("\"'")))
            at = _ts(v, now)
        elif k in wins:
            for sep in ("@", "/"):
                if sep in v: v, rt = v.split(sep, 1); resets[k] = _ts(rt, now, True); break
            try: vals[k] = float(v.rstrip("%"))
            except ValueError: pass
        else:
            w = next((x for x in wins if x in k), None)
            if w and any(z in k for z in ("reset", "renew", "until", "expire", "resets")):
                resets[w] = _ts(v, now, True)
            elif go_resets and k in ("resets", "reset", "resets_at", "renewal"):
                for part in re.split(r"[,;]", v):
                    if mm := re.match(r"(rolling|weekly|monthly)[:=](.+)", part): resets[mm[1]] = _ts(mm[2], now, True)
    return vals, resets, at, dated


def _in_reset(line, w, base):
    mm = re.search(rf"\b{w}\b[^;\n]*?\bin\s+(\d+(?:\.\d+)?)\s*(day|hour|hr|min)", line, re.I)
    if not mm: return None
    return base + float(mm[1]) * {"day": 86400, "hour": 3600, "hr": 3600, "min": 60}[mm[2].lower()]


def meter_line(line, now=None):
    """Parse one METERS.md line (`lane daily=NN weekly=NN at=YYYY-MM-DD HH:MMZ ...`) into used %, reset epochs, timestamp and dated flag."""
    now = _now(now)
    line = str(line or "").strip()
    if not line or line.startswith("#"): return None
    line = _AT_RE.sub(r"\1T\2", line)
    lane, held = line.split()[0], "(held)" in line
    vals, resets, at, dated = _meter_fields(line, now, QWINS)
    base = at if at is not None else now
    for w in QWINS:
        if w in resets:
            continue
        mm = re.search(rf"\b{w}\b(?:(?!\b(?:5h|daily|weekly|monthly)\b)[^;\n]){{0,40}}?\bresets?\b[^;\n]*?(?:~|at\s+)?((?:\d{{4}}-\d\d-\d\d[ T])?\d\d:\d\d)Z?", line, re.I)
        if mm:
            if e := _ts(mm[1], base, future=True): resets[w] = e
            continue
        if e := _in_reset(line, w, base): resets[w] = e
    return {"lane": lane, "line": line, "used": vals, "resets": resets, "at": at, "dated": dated, "held": held}


def meter_stale(m, now=None, windows=None):
    """True when a meter reading may not block: no date, older than 12 h, or older than its window's reset."""
    if not m or not m.get("dated") or m.get("at") is None: return True
    now = _now(now); at = m["at"]
    if now - at > 12 * 3600: return True
    resets = dict(m.get("resets") or {})
    for w in windows or []:
        if not resets.get(w.get("kind")): resets[w["kind"]] = next_window_reset(w, at, at)
    times = [t for t in resets.values() if t]
    return bool(times) and now >= min(times)


def write_meter_line(root, lane, vals=None, resets=None, now=None, extra=None, held=False, at=None, replace=True, note=""):
    """Write one dated METERS.md line for a lane (shared by `swarm meter` and quota_probe); replaces older lane lines when replace.
    The read-modify-write runs under a file lock and writes a unique temp file: concurrent callers lose no lane line."""
    root = pathlib.Path(root); now = _now(now); at = now if at is None else at
    root.mkdir(parents=True, exist_ok=True)
    p = root / "METERS.md"
    with open(root / "METERS.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            lines = p.read_text().splitlines() if p.exists() else []
            keep = [l for l in lines if not (replace and l.split(None, 1)[:1] == [lane])]
            parts = [f"{k}={v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else f"{k}={v}" for k, v in (vals or {}).items()]
            parts += [f"reset_{k}={iso_ts(t)}" for k, t in (resets or {}).items() if t]
            parts += [f"{k}={v}" for k, v in (extra or {}).items() if v is not None]
            line = f"{lane} " + " ".join(parts) + f" at={time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(at))}" + (" (held)" if held else "") + note
            keep.append(line)
            fd, tmp_name = tempfile.mkstemp(dir=str(root), prefix=".METERS.md.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as fh: fh.write("\n".join(keep) + "\n")
                os.replace(tmp_name, p)
            except BaseException:
                try: os.unlink(tmp_name)
                except OSError: pass
                raise
            return line
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def iso_ts(ts):
    """UTC ISO minute timestamp for display, empty for None."""
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ts)) if ts else ""


def _ts(v, now, future=False):
    """Epoch seconds from ISO, HH:MMZ (relative to now) or epoch digits; None when unparseable."""
    v = str(v).strip().strip("\"'")
    if not v: return None
    if re.fullmatch(r"\d{9,}(?:\.\d+)?", v): return float(v)
    m = re.fullmatch(r"(?:(\d{4})-(\d\d)-(\d\d)[T ])?(\d\d):(\d\d)(?::(\d\d))?Z?", v)
    if m:
        y, mo, d, h, mi, se = m.groups()
        try:
            day = (int(y), int(mo), int(d)) if y else time.gmtime(now)[:3]
            e = calendar.timegm((*day, int(h), int(mi), int(se or 0)))
        except Exception:
            return None
        if y: return e
        if future:
            while e <= now: e += 86400
        elif e > now + 300:
            e -= 86400
        return e
    try:
        x = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        return (x if x.tzinfo else x.replace(tzinfo=dt.timezone.utc)).timestamp()
    except Exception:
        return None


def go_meter(path=None, now=None, text=None):
    """Latest METERS.md `go ...` line parsed: used/remaining percent per window, reset epochs, meter timestamp, stale flag."""
    now = _now(now)
    mtime = None
    if text is None:
        try: p = pathlib.Path(path); mtime = p.stat().st_mtime; text = p.read_text()
        except (OSError, TypeError): return None
    lines = [_AT_RE.sub(r"\1T\2", l.strip()) for l in str(text).splitlines() if l.strip().startswith("go ")]
    if not lines: return None
    line, held = lines[-1], "(held)" in lines[-1]
    vals, resets, at, dated = _meter_fields(line, now, GO_WINS, r"\s+", go_resets=True)
    for w in GO_WINS:
        if w not in resets and w in line and (e := _in_reset(line, w, now)): resets[w] = e
    if at is None and mtime is not None: at, dated = mtime, False   # file mtime is not a meter date
    stale = not dated or at is None or (now - at) > GO_STALE_S
    remaining = {k: round(100 - v, 2) for k, v in vals.items()}
    return {"line": line, "used": vals, "remaining": remaining, "resets": resets,
            "at": at, "dated": dated, "stale": stale, "held": held}


def go_summary(m):
    """One-line Go meter readout: weekly/monthly used, remaining, reset time, meter timestamp, stale/held flags."""
    if not m: return "go meter: none"
    parts = [f"{w} {m['used'][w]:g}% used, {max(0.0, 100 - m['used'][w]):g}% remaining, resets {iso_ts(m['resets'].get(w)) or 'unknown'}"
             for w in ("weekly", "monthly") if w in m["used"]]
    extra = (" (held)" if m["held"] else "") + (" (STALE: undated or older than its window)" if m["stale"] else "")
    return "go " + "; ".join(parts) + f"; meter at {iso_ts(m['at']) or 'unknown'}; meter age {((time.time() - m['at']) / 3600 if m.get('at') else 0):.1f}h" + extra


DAYS = {d: i for i, d in enumerate(("mon", "tue", "wed", "thu", "fri", "sat", "sun"))}


def reset_window(spec, now):
    """(start, end) epoch seconds of the UTC reset window holding now: rolling:SECONDS | daily | weekly:mon | monthly:DAY."""
    kind, _, arg = spec.partition(":")
    if kind == "rolling":
        s = int(arg or 5 * 3600); a = now - now % s
        return a, a + s
    if kind not in ("daily", "weekly", "monthly"): raise ValueError(f"reset {spec}")
    resets = {"daily": "fixed 00:00Z", "weekly": f"fixed {arg or 'mon'} 00:00Z", "monthly": f"fixed {arg or '1'} 00:00Z"}[kind]
    return _fixed_bounds(kind, _parse_resets(resets, kind), now)


def window_of(lane, now):
    """First of a lane's windows [{days, utc, cap_mult, price_mult}] holding now (UTC); else cap_mult and price_mult 1."""
    t = time.gmtime(now); mins = t.tm_hour * 60 + t.tm_min
    for w in lane.get("windows", []):
        if not (isinstance(w, dict) and "days" in w and "utc" in w):
            continue   # quota windows carry kind/resets, not a schedule slot
        a, _, b = ("mon-sun" if w["days"] == "all" else w["days"]).partition("-")
        s, e = (int(x[:2]) * 60 + int(x[3:]) for x in w["utc"].split("-"))
        late = s > e and mins < e   # after midnight an overnight window still belongs to the day it started
        if (t.tm_wday - late - DAYS[a]) % 7 <= (DAYS[b or a] - DAYS[a]) % 7 and (s <= mins < e if s <= e else mins >= s or late):
            return {"cap_mult": w.get("cap_mult", 1.0), "price_mult": w.get("price_mult", 1.0)}
    return {"cap_mult": 1.0, "price_mult": 1.0}


QUOTA_WIN_S = {k: v for k, v in QWIN_S.items() if k != "rolling"}
FREE_LANES = {"free", "hy4free", "mimofree"}
PAYG_LANES = {"primepaid"}
DEFAULT_TARGET = 0.25
FLAT_NAMES = {"commandcode", "omp", "vercel", "opendesign", "fireworks", "go", "godeepseek", "deepseek",
              "prime", "codex", "flyrouter"}


def _norm_kind(k):
    s = str(k or "").strip().lower().replace("_", "").replace("-", "")
    if s in ("5h", "5hr", "5hrs", "5hour", "5hours", "window5h", "rolling5h", "rolling"): return "5h"
    if s in ("day", "daily", "24h"): return "daily"
    if s in ("week", "weekly", "7d"): return "weekly"
    if s in ("month", "monthly", "30d", "pass"): return "monthly"
    return None


def _parse_resets(spec, kind):
    raw = str(spec or "").strip().lower() or ("rolling" if kind == "5h" else "fixed")
    if raw.startswith("roll"): return {"mode": "rolling"}
    wd = next((i for d, i in DAYS.items() if re.search(rf"\b{d}[a-z]*\b", raw)), None)
    tm = re.search(r"(\d{1,2}):(\d{2})", raw); hour, minute = (int(tm[1]), int(tm[2])) if tm else (0, 0)
    day = next((int(x) for x in re.findall(r"\b(\d{1,2})\b", re.sub(r"\d{1,2}:\d{2}", " ", raw)) if 1 <= int(x) <= 31), 1) if kind == "monthly" else 1
    return {"mode": "fixed", "weekday": wd if kind == "weekly" and wd is not None else 0, "day": day, "hour": hour, "minute": minute}


def _fixed_bounds(kind, spec, now):
    dur = QUOTA_WIN_S[kind]; t = time.gmtime(now); day0 = calendar.timegm((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0))
    hm = spec["hour"] * 3600 + spec["minute"] * 60
    if kind == "monthly":
        cand = lambda y, m: calendar.timegm((y, m, min(spec["day"], calendar.monthrange(y, m)[1]), spec["hour"], spec["minute"], 0))
        y, m = t.tm_year, t.tm_mon; b = cand(y, m)
        if b > now: y, m = (y, m - 1) if m > 1 else (y - 1, 12); b = cand(y, m)
        return b, cand(y + (m == 12), m % 12 + 1)
    span = {"daily": 86400, "weekly": 7 * 86400}.get(kind, dur)
    b = day0 + hm
    if kind == "weekly": b -= ((time.gmtime(b).tm_wday - spec["weekday"]) % 7) * 86400
    elif kind != "daily": b += ((now - b) // dur) * dur
    b -= (b > now) * span
    return b, b + span


def _norm_window(w):
    if not isinstance(w, dict) or "kind" not in w: return None
    kind = _norm_kind(w.get("kind"))
    if not kind: return None
    resets = w.get("resets", w.get("reset", "rolling" if kind == "5h" else "fixed"))
    out = dict(w); out["kind"], out["resets"] = kind, resets
    return out


def _lane_name(L, name=None):
    return str(name or L.get("name") or L.get("lane") or "").lower()


def _text(L, key):
    return str(L.get(key, "") or "").lower()


def is_free_lane(L, name=None):
    n = _lane_name(L, name)
    return n in FREE_LANES or L.get("free") is True or L.get("cost") == "free" or "free" in n or "free" in _text(L, "gateway")


def is_payg_lane(L, name=None):
    if is_free_lane(L, name): return False
    n = _lane_name(L, name); gw = _text(L, "gateway"); model = _text(L, "model")
    return bool(L.get("fallback") or L.get("payg") or L.get("pay_as_you_go") or n in PAYG_LANES
                or gw == "zen" or "/zen/" in model or model.startswith("zen/"))


def lane_is_paid(L, name=None):
    """A lane that draws on paid credit (paid: true, payg billing, or a paygo/zen lane; free lanes excluded)."""
    if is_free_lane(L, name) or _text(L, "cost") == "free" or "free" in _text(L, "model"): return False
    return L.get("paid") is True or L.get("billing") == "payg" or is_payg_lane(L, name)


def lane_kind(L, name=None):
    if is_free_lane(L, name): return "free"
    if is_payg_lane(L, name): return "payg"
    n = _lane_name(L, name)
    return "flat" if (n in FLAT_NAMES or any(L.get(k) for k in ("budget_jobs", "plan_usd", "plan_period", "meter_url", "quota_windows", "quota_target", "pool"))) else "other"


def is_flat_plan(L, name=None):
    return lane_kind(L, name) == "flat"


def quota_windows(lane, name=None):
    """A lane's meter windows [{kind: 5h|daily|weekly|monthly, resets: rolling|fixed time}]. Pricing windows (days/utc) are skipped."""
    ws = [nw for key in ("quota_windows", "windows") for w in (lane.get(key) or []) if (nw := _norm_window(w))]
    if ws: return ws
    for key in (_lane_name(lane, name), str(lane.get("gateway", "")).lower(), str(lane.get("model", "")).lower().split("/", 1)[0]):
        if key in WINDOW_TABLE: return [{**w, "kind": _norm_kind(w["kind"])} for w in WINDOW_TABLE[key]]
    r = str(lane.get("reset", "") or ""); arg = lambda d: r.split(":", 1)[1] if ":" in r else d
    if r.startswith("rolling:"):
        try: secs = int(arg("18000"))
        except ValueError: secs = 18000
        return [{"kind": "5h", "resets": "rolling", "_seconds": secs}] if secs == 18000 else [{"kind": "daily", "resets": r}]
    if r.startswith("daily"): return [{"kind": "daily", "resets": "fixed 00:00Z"}]
    if r.startswith(("weekly", "monthly")):
        kind = r.partition(":")[0]
        return [{"kind": kind, "resets": f"fixed {arg('mon' if kind == 'weekly' else '1')} 00:00Z"}]
    return [{"kind": "daily", "resets": "fixed 00:00Z"}] if lane_kind(lane, name) == "flat" else []


def reading_reset(win, at):
    """Epoch until which a meter reading taken at `at` for this window stays valid (rolling windows are their length from it)."""
    kind = _norm_kind(win.get("kind")) or "daily"; dur = QUOTA_WIN_S[kind]
    spec = _parse_resets(win.get("resets"), kind)
    return at + dur if spec["mode"] == "rolling" else _fixed_bounds(kind, spec, at)[1]


def quota_target(R, lane=None):
    """Target used fraction for flat-plan lanes (default 0.25; config quota_target / quota.target_pct / lane quota_target)."""
    R = R if isinstance(R, dict) else {}
    L = (R.get("lanes") or {}).get(lane, {}) if lane is not None else {}
    v = L.get("quota_target", L.get("target_pct", L.get("target"))) if isinstance(L, dict) else None
    if v is None:
        q, fair, fs = (R.get(k) if isinstance(R.get(k), dict) else {} for k in ("quota", "fair", "fair_share"))
        v = next((x for x in (R.get("quota_target"), R.get("target_pct"), fair.get("target"), fs.get("target"), q.get("target_pct"), q.get("quota_target"), q.get("target"), q.get("flat_target")) if x is not None), None)
    try: v = float(v)
    except (TypeError, ValueError): v = DEFAULT_TARGET
    return max(0.0, v / 100.0 if v > 1.5 else v)


def _kind_from_label(k):
    s = str(k or "").lower().replace("_", "").replace("-", "").replace("window", "")
    for kind, tokens in (("5h", ("5h", "rolling", "session")), ("daily", ("day", "24h")), ("weekly", ("week", "7d")), ("monthly", ("month", "30d", "pass"))):   # "session" is Fireworks' name for 5h
        if s and any(t in s for t in tokens): return kind
    return None
