"""Pure slot allocator for lanes inside a fixed total (imports core.rules only): a per-lane maximum cap (default 8),
the provider concurrency clamp, and lending idle slots from lanes with no eligible work to healthy lanes with work.
Pay-as-you-go, parked, held, spent and off lanes never receive extra slots. `allocate()` reads no file and no clock;
it returns `(new_caps, moves_with_reasons, unplaceable_slots)`."""
import logging
import calendar, collections, contextlib, fcntl, json, math, re, sqlite3, sys, time
from dataclasses import dataclass, replace
from pathlib import Path

from swarm.core import settings
from swarm.core.rules import _u, _val

SRC = Path(__file__).resolve().parents[2]   # the folder that holds the swarm package
SPIKE_N, SPIKE_S = 4, 20 * 60
SPIKE = re.compile(r"fail rc=\d|stuck|stalled|refused")   # quota and rate limits already hold the lane; "nothing to change" is the brief, not the lane
CAP_STEP, CAP_MAX, CAP_FLOOR = 1.25, 2.0, 0.5


@dataclass(frozen=True)
class Lane:
    cap: int
    lo: int = 1
    hi: int = 8
    off: str = ""
    stay: str = ""
    idle: bool = False
    full: bool = False
    ahead: float | None = 0
    landed: float = 0
    usd: float = 0
    public_only: bool = False
    moved: int = 0
    payg: bool = False
    provider_max_concurrency: int | None = None
    parked: bool = False
    held: bool = False
    spent: bool = False
    active: int = 0


def _now(now=None):
    return time.time() if now is None else now


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ts)) if ts else ""


def _as_int(v, default=0):
    try: return int(v)
    except (TypeError, ValueError): return default


def _lanes_dict(lanes):
    return {str(k): v for k, v in lanes.items()}


def _off(x):
    off = _val(x, "off", "")
    if isinstance(off, str) and off.strip(): return off.strip()
    if _u(off): return "held"
    for k in ("held", "parked", "spent"):
        if _u(_val(x, k)): return k
    return ""


def _payg(x):
    b = _val(x, "billing")
    return _u(_val(x, "payg")) or (isinstance(b, str) and b.strip().lower() == "payg")


def _ahead(x):
    v = _val(x, "ahead")
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _info(x, max_cap):
    hi = min(max_cap if (h := _val(x, "hi", max_cap)) is None else _as_int(h, max_cap), max_cap)
    for k in ("max_cap", "ceiling"):
        if (v := _val(x, k)) is not None: hi = min(hi, _as_int(v, hi))
    prov = _as_int(v, hi) if (v := _val(x, "provider_max_concurrency")) is not None else None
    clamped = prov is not None and prov < hi
    if prov is not None: hi = min(hi, prov)
    active = max(0, _as_int(_val(x, "active", 0), 0))
    return dict(hi=max(0, hi), lo=max(0, _as_int(_val(x, "lo", 1), 1)),
                active=active, off=_off(x),
                stay=str(_val(x, "stay", "") or ""), idle=_u(_val(x, "idle")), full=_u(_val(x, "full")), ahead=_ahead(x),
                landed=_val(x, "landed", 0) or 0, usd=_val(x, "usd", 0) or 0,
                public_only=_u(_val(x, "public_only")), payg=_payg(x), prov_clamped=clamped)


def _elig_map(lanes, eligible_counts):
    """Explicit eligibility normalized once: every lane has an integer count, missing lanes none."""
    if eligible_counts is None: return None
    out = {str(k): _as_int(v, 0) for k, v in dict(eligible_counts).items()}
    return {**dict.fromkeys(lanes, 0), **out}


def _has_elig(elig, name):
    return elig is not None and elig[name] > 0


def _no_elig(elig, name):
    return elig is not None and elig[name] == 0


def _better(meta, g, t, band, private_waits, elig):
    gm, tm = meta[g], meta[t]
    need = _has_elig(elig, t) if elig is not None else tm["full"]
    if not need or tm["idle"] or tm["ahead"] is None or tm["ahead"] > band: return False
    if private_waits and tm["public_only"] and not gm["public_only"]: return False
    return gm["idle"] or (gm["ahead"] or 0) > band or (tm["ahead"] < -band and (gm["ahead"] or 0) >= -band)


def allocate(lanes, total, band=10, moves=3, private_waits=False, eligible_counts=None, max_cap=8):
    """Return (new_caps, moves_with_reasons, unplaceable_slots).

    `lanes` maps name -> Lane/dict; `total` is the fixed fleet total. `total` is
    kept (`sum(new_caps) <= total`) and filled to `total` whenever a healthy
    lane has headroom. `eligible_counts` maps lane -> eligible waiting briefs;
    lanes with 0 lend spare slots to healthy lanes with >0 eligible briefs.
    """
    lanes = _lanes_dict(lanes)
    total = _as_int(total, 0)
    max_cap = _as_int(max_cap, 8)
    band = band if isinstance(band, (int, float)) and not isinstance(band, bool) and band else 10
    elig = _elig_map(lanes, eligible_counts)
    meta, orig, caps, why = {}, {}, {}, {}
    moved = {}
    for n, x in lanes.items():
        meta[n] = _info(x, max_cap)
        m = meta[n]
        orig[n] = _as_int(_val(x, "cap", 0), 0)
        moved[n] = _as_int(_val(x, "moved", 0), 0)
        if m["off"] or m["hi"] <= 0:
            caps[n] = 0
            w = m["off"] or "no room"
        elif not orig[n]:
            caps[n] = 0 if m["payg"] else 1
            w = "back: one job tests it"
        else:
            if m["ahead"] is None:
                m["lo"] = m["hi"] = min(orig[n], m["hi"])   # a stale quota reading moves nothing; hard limits still apply
            caps[n] = min(max(orig[n], m["lo"]), m["hi"])
            w = f"clamped to provider concurrency {m['hi']}" if m["prov_clamped"] else m["stay"] or "inside its bounds"
        if caps[n] != orig[n]:
            why[n] = w

    def step(n, d, reason):
        caps[n] += d
        moved[n] = d
        why[n] = reason

    def floor(n):
        return max(meta[n]["lo"], meta[n]["active"])

    def givers():
        names = [n for n, x in lanes.items() if caps[n] > floor(n) and not meta[n]["off"]]
        return sorted(names, key=lambda n: (not (meta[n]["idle"] or _no_elig(elig, n)),
                                            moved[n] > 0,
                                            private_waits and not meta[n]["public_only"],
                                            -(meta[n]["ahead"] or 0) // band,
                                            -meta[n]["usd"], meta[n]["landed"]))

    def takers():
        names = [n for n, x in lanes.items() if not (meta[n]["off"] or meta[n]["stay"] or meta[n]["payg"] or orig[n] <= 0
                 or not 0 < caps[n] < meta[n]["hi"] or moved[n] < 0 or _no_elig(elig, n))]
        return sorted(names, key=lambda n: (not _has_elig(elig, n) if elig is not None else False,
                                            meta[n]["idle"], private_waits and meta[n]["public_only"],
                                            meta[n]["ahead"] is None, (meta[n]["ahead"] or 0) > band,
                                            meta[n]["usd"], -meta[n]["landed"]))

    while sum(caps.values()) > total and (g := givers()):
        step(g[0], -1, "back to the fixed total")
    while sum(caps.values()) < total and (t := takers()):
        step(t[0], 1, "takes a free slot")
    def find_pair(ts, gs, ok):
        return next(((g, t) for t in ts for g in gs if g != t and moved[g] <= 0 and ok(g, t)), None)

    for _ in range(max(0, _as_int(moves, 0))):
        gs, ts = givers(), takers()
        pair = None
        if elig is not None:
            pair = find_pair(ts, gs, lambda g, t: _no_elig(elig, g) and _has_elig(elig, t))
        if not pair:
            pair = find_pair(ts, gs, lambda g, t: _better(meta, g, t, band, private_waits, elig))
        if not pair:
            break
        g, t = pair
        if elig is not None and _no_elig(elig, g) and _has_elig(elig, t):
            greason = f"no eligible work: lends to {t}"
        elif meta[g]["idle"]:
            greason = f"idle: lends to {t}"
        else:
            greason = f"quota {meta[g]['ahead'] or 0:+.0f} points: gives to {t}"
        step(g, -1, greason)
        ta = meta[t]["ahead"]
        treason = f"from {g}, " + (f"quota {ta:+.0f} points" if ta is not None and ta < -band else "full with work waiting")
        step(t, 1, treason)
    if sum(caps.values()) > total:
        for n in sorted(caps, key=lambda k: caps[k], reverse=True):
            while caps[n] > 0 and sum(caps.values()) > total:
                step(n, -1, "back to the fixed total")
    unplaced = max(0, total - sum(caps.values()))
    moves_out = {n: why[n] for n in caps if why.get(n) and caps[n] != orig[n]}
    return dict(caps), moves_out, unplaced


# ---- the rebalancer (the only code that moves shares), lane holds and provider parks (runtime hooks arrive in env)
ASK_S = 60
MIN_JOBS = 8


def _waits(rows, lane, env):
    return sum(r[1] == lane and bool(env.WAITS.search(r[3])) for r in rows)


def _moves_line(new):
    return "; ".join(f"{k} {o}->{c} ({w})" for k, (o, c, w) in new.items())


def _quota(R, lane, now, env):
    try: return env.routing.lane_quota(R, lane, env.ROOT, now)
    except Exception: return None


def _onset(lane, env):
    return env.tele().limits(lane)[1] if env.telemetry_file(env.ROOT).exists() else None


def doctor(lane, *, env):
    return env.swarm("doctor", lane)[1].split()[1:2] == ["ok"]


def ask_held(st, lanes, *, env):
    """The held lanes that answer a live call, longest unasked first. A silent provider takes the whole 120 s of its call and the
    tune pass is killed at 240 s, so no new call starts after ASK_S: the rest are asked first on the next pass."""
    asked, t0, ok = st.setdefault("doctor", {}), time.time(), set()
    for lane in sorted(lanes, key=lambda x: asked.get(x, 0)):
        if time.time() - t0 > ASK_S: break
        if env.doctor(lane): ok.add(lane)
        asked[lane] = time.time()
    return ok


def cap_rate(rows, lane, *, env):
    """(ok, done) for a cap move: a failure counts only when telemetry blames the provider, not the brief, the host or the swarm."""
    tm, bad = env.tele(), 0
    for r in rows:
        if r[1] == lane and len(r) > 3 and r[3].startswith("fail"):
            bad += tm.classify(r[3], r[4] if len(r) > 4 else "", env.read(env.ROOT / "out" / f"{r[2]}.{lane}.log")[-2000:], r[2])[1] == "provider"
    ok = env.sw.lane_rate(rows, lane)[0]
    return ok, ok + bad


def rate_cut(ok1, done1, waits1, ok2, done2):
    """Why a pool lane must not grow: <80% success (a thin hour is judged on two) or a quota hold in the last hour; else ''."""
    ok, done, win = (ok1, done1, "1h") if done1 >= MIN_JOBS else (ok2, done2, "2h")
    return f"{ok}/{done} success {win}" if done >= MIN_JOBS and ok * 100 < 80 * done else f"{waits1} quota holds 1h" if waits1 else ""


def slowed(lane, *, env):
    """Why telemetry calls the lane degraded, or None; not its "1h success", which counts every failure (cap_rate judges success)."""
    why = env.tele().degraded(None, lane) if env.telemetry_file(env.ROOT).exists() else None
    return None if (why or "").startswith("1h success") else why


def pool_used(R, lane, now=None, *, env):
    """Binding-window used fraction of a pool lane from real readings only; None when the lane has no reading."""
    q = _quota(R, lane, now or time.time(), env)
    return float(q["meter_used"]) if q and q.get("meter_used") is not None else None


def pool_held(R, lane, rows, now=None, *, env):
    """The lane or its gateway is quota/429-held: a live hold in pauses.json, or a quota/rate-limit row in the window."""
    L = R["lanes"].get(lane, {})
    if env.routing.lane_held(env.jload(env.ROOT / "pauses.json", {}).get("holds", {}), lane, L, now or time.time()): return True
    return any(len(r) > 3 and r[1] == lane and env.WAITS.search(r[3]) for r in rows)


def queue_wait_min(*, env):
    """Minutes the oldest queued brief has waited (0 when the queue is empty)."""
    ages = []
    for f in (env.ROOT / "queue").glob("*.md"):
        try: ages.append(time.time() - f.stat().st_mtime)
        except OSError: pass
    return max(ages) / 60 if ages else 0.0


def cap_total(R, lanes):
    """What the caps of these lanes must add up to: the config schedule.total (the running total of all lanes) less the
    caps of every other lane. Without a total, their current sum."""
    total = int((R.get("schedule") or {}).get("total") or 0)
    if not total: return sum(int(R["lanes"][n].get("cap") or 0) for n in lanes)
    return total - sum(int(v.get("cap") or 0) for n, v in R["lanes"].items() if n not in lanes)


PROVIDER_PARK_N, PROVIDER_PARK_S = 5, 30 * 60


def provider_park(st, now=None, *, env):
    """Park a lane at cap 0 for 30 min after 5 provider failures with no success between, then restore its cap (state in tune_state.json)."""
    now = _now(now); R = env.sw.load()
    parked, after = dict(st.get("provider_park", {})), dict(st.get("provider_park_after", {}))
    changes, out = {}, []
    for lane, p in list(parked.items()):
        if now < p["until"]: continue
        parked.pop(lane); after[lane] = _iso(now)
        cap = R["lanes"].get(lane, {}).get("cap")
        if cap is not None and cap <= R.get("bounds", {}).get(lane, [0])[0] and cap < p["cap"]:   # still where the park left it
            back = 1 if R.get("rebalance", {}).get("live") else p["cap"]   # rebalance grows it again once that job worked
            changes[lane] = (cap, back, "provider park over after 30 min")
            out.append(f"{lane} {cap}->{back} (provider park over)")
    if env.telemetry_file(env.ROOT).exists():
        try:
            con = env.tele().connect(ro=True)
            for lane, v in R["lanes"].items():
                cap = v.get("cap", 0)
                if not cap or lane in parked or lane in changes: continue
                worked = con.execute("SELECT max(ended) FROM jobs WHERE lane=? AND ok=1", (lane,)).fetchone()[0] or ""   # a job that succeeded since ends the streak
                rows = con.execute("SELECT blame FROM failures WHERE lane=? AND blame!='restart' AND cause!='provider_retry' AND cause != 'billing_402' AND ts>=? AND ts>? ORDER BY ts DESC, job LIMIT ?",
                                   (lane, after.get(lane, ""), worked, PROVIDER_PARK_N)).fetchall()
                if len(rows) >= PROVIDER_PARK_N and all(b == "provider" for (b,) in rows):
                    parked[lane] = {"cap": cap, "until": now + PROVIDER_PARK_S}
                    changes[lane] = (cap, 0, f"{PROVIDER_PARK_N} consecutive provider failures; parked 30m")
                    out.append(f"{lane} {cap}->0 (provider park 30m)")
            con.close()
        except Exception as exc: logging.getLogger(__name__).debug("allocator telemetry read failed: %s", type(exc).__name__)
    if changes and not env.DRY: env.save_caps(changes, _iso(now))
    if not env.DRY:
        if parked: st["provider_park"] = parked
        else: st.pop("provider_park", None)
        if after: st["provider_park_after"] = after
    return "; ".join(out)


def quota_ahead(R, lane, now, stale_s, *, env):
    """Points of quota used ahead of an even spend in the lane's worst window: 0 without a metered window, None without a fresh reading."""
    if not env.routing.quota_windows(R["lanes"][lane], lane): return 0
    q = env.routing.lane_quota(R, lane, env.ROOT, now)
    if q["age_s"] is None or q["age_s"] > stale_s: return None
    left = lambda w: min(1, max(0, (w["reset_at"] - now) / env.routing.QWIN_S[w["kind"]])) if w["reset_at"] else 0   # no known reset: judged against the whole target
    return max((w["used_pct"] - q["target_pct"] * (1 - left(w)) for w in q["windows"] if w["used_pct"] is not None), default=None)


def spiking(names, *, env):
    """{lane: why} for lanes mostly failing, refusing or stalled in the last 20 min; 3 or more at once is a shared cause and names none."""
    ends = {}
    for r in env.sw.status_rows(SPIKE_S / 3600):
        if len(r) > 3 and r[1] in names and (r[3] == "ok" or SPIKE.match(r[3])): ends.setdefault(r[1], {})[r[2]] = r[3] != "ok"
    hit = {n: f"{sum(e.values())}/{len(e)} bad in 20 min" for n, e in ends.items() if len(e) >= SPIKE_N and sum(e.values()) * 4 >= 3 * len(e)}
    return hit if len(hit) < 3 else {}


def cap_mult_up(mult):
    """One clean finish or land step: x1.25, capped at 2x the lane's base."""
    return min(CAP_MAX, float(mult) * CAP_STEP)


def cap_mult_down(mult):
    """A 429 or quota error halves the multiplier, with a floor below 1 so a small base can go under one slot."""
    return max(CAP_FLOOR, float(mult) / 2)


def cap_from_mult(base, mult, hi=None):
    """Whole slots for a base cap times the lane's cap_mult; 0 is allowed (no minimum of one slot)."""
    cap = max(0, math.floor(float(base) * float(mult) + 1e-9))
    return min(cap, hi) if hi is not None else cap


def _cap_entry(st, lane, cap):
    """Per-lane cap_mult state (tune_state.json): multiplier, base share, last applied cap, growth cooldown and seen events."""
    entries = st.setdefault("cap_mult", {})
    e = entries.get(lane)
    if not isinstance(e, dict):
        e = entries[lane] = {}
    e.setdefault("mult", 1.0)
    e.setdefault("base", float(cap))
    e.setdefault("last_up", 0.0)
    e.setdefault("pending", 0)
    for k in ("seen_fin", "seen_land", "seen_err"):
        if not isinstance(e.get(k), list): e[k] = []
    if "applied" not in e:
        e["applied"] = cap
    elif _as_int(e.get("applied"), cap) != cap:   # operator or another owner changed the cap: start again from it
        e.update(mult=1.0, base=float(cap), applied=cap, last_up=0.0, pending=0)
        e.pop("lent", None)
    return e


def _iso_ts(ts):
    """Epoch seconds from an ISO UTC stamp, or None."""
    if not ts: return None
    text = str(ts).strip().replace("T", " ").rstrip("Z")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try: return calendar.timegm(time.strptime(text[:len("2026-01-01 00:00:00")], fmt))
        except (ValueError, OverflowError): pass
    try: return float(ts)
    except (TypeError, ValueError): return None


def cap_events(st, R, now, cfg, *, env):
    """Apply new clean finishes, merge-train lands and 429/quota errors to each lane's cap_mult.

    A clean finish (an ok job row or STATUS ok row) or a merge-train lands row steps x1.25 with a cooldown
    (rebalance.reversal_s); a land whose job was already counted as a clean finish is ignored. A 429/quota
    failure halves the multiplier at once and clears pending growth. Events are deduped by job/brief id.
    """
    entries = {n: _cap_entry(st, n, _as_int(v.get("cap", 0), 0)) for n, v in R["lanes"].items()}
    since_ep = now - max(3600.0, float(cfg.get("landed_hours") or 24) * 3600)
    since = _iso(since_ep)
    ev = {n: [] for n in entries}
    seen = {n: {"fin": set(entries[n]["seen_fin"]), "land": set(entries[n]["seen_land"]), "err": set(entries[n]["seen_err"])} for n in entries}

    def add(lane, kind, key, ts=None):
        if lane not in entries: return
        s = seen[lane][kind]
        if key in s: return
        s.add(key)
        ev[lane].append(((_iso_ts(ts) or now) if ts else now, kind, key))

    db = env.telemetry_file(env.ROOT)
    if db.exists():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                finish_ids = set()
                if "jobs" in tables:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
                    q = "SELECT id, lane, " + ("ended" if "ended" in cols else "''") + " FROM jobs WHERE ok=1"
                    if "ended" in cols: q += " AND ended>=?"; rows = con.execute(q, (since,)).fetchall()
                    else: rows = con.execute(q).fetchall()
                    for jid, lane, ts in rows:
                        finish_ids.add(str(jid)); add(lane, "fin", str(jid), ts)
                if "lands" in tables:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(lands)")}
                    ts_col = "proof_ts" if "proof_ts" in cols else "ts" if "ts" in cols else ""
                    out = " AND coalesce(outcome,'')=''" if "outcome" in cols else ""
                    sel_ts = ts_col or "''"
                    q = f"SELECT brief_id, job_row_id, {sel_ts} FROM lands WHERE 1=1{out}"
                    if ts_col:
                        q += f" AND ({ts_col}>=? OR ts>=?)" if ts_col == "proof_ts" and "ts" in cols else f" AND {ts_col}>=?"
                    args = (since, since) if ts_col == "proof_ts" and "ts" in cols else (since,) if ts_col else ()
                    for bid, jid, ts in con.execute(q, args).fetchall():
                        if not (bid or jid): continue
                        if jid is not None and str(jid) in finish_ids: continue   # land of a finish already counted this pass
                        lane = None
                        if jid is not None and "jobs" in tables:
                            r = con.execute("SELECT lane FROM jobs WHERE id=?", (str(jid),)).fetchone()
                            lane = r[0] if r else None
                        if lane is None and jid is not None:
                            lane = next((n for n in entries if str(jid) in seen[n]["fin"]), None)
                        if lane is None and bid is not None:
                            lane = next((n for n in entries if str(bid) in seen[n]["fin"]), None)
                        if lane is None: continue
                        key = str(bid or jid)
                        if key in seen[lane]["land"]: continue
                        if jid is not None and str(jid) in seen[lane]["fin"]: continue
                        if bid is not None and str(bid) in seen[lane]["fin"]: continue
                        seen[lane]["land"].add(key)
                        ev[lane].append(((_iso_ts(ts) or now) if ts else now, "land", key))
                if "failures" in tables:
                    cols = {r[1] for r in con.execute("PRAGMA table_info(failures)")}
                    keyc = "job" if "job" in cols else "rowid"
                    tsc = "ts" if "ts" in cols else "''"
                    detc = "detail" if "detail" in cols else "''"
                    q = f"SELECT {keyc}, lane, {tsc}, {detc} FROM failures WHERE cause IN ('rate_limit_429','rate_limit','quota')"
                    if tsc != "''": q += " AND ts>=?"
                    q += " AND (blame IS NULL OR blame='' OR blame='provider')" if "blame" in cols else ""
                    rows = con.execute(q, (since,)).fetchall() if tsc != "''" else con.execute(q).fetchall()
                    newest = {}
                    row_lanes = set()
                    for key, lane, ts, det in rows:
                        add(lane, "err", str(key), ts)
                        if lane in entries: row_lanes.add(lane)
                        if (m := re.search(r"Too many concurrent requests[^|\n]*\(limit: (\d+)\)", det or "")) and lane in entries and str(ts or "") >= newest.get(lane, ("",))[0]:
                            newest[lane] = (str(ts or ""), int(m[1]))
                    for lane, (_ts, n) in newest.items(): entries[lane]["provider_max_concurrency"] = n   # the provider's own limit, learned from its 429
                    for lane, e in entries.items():
                        if "provider_max_concurrency" in e and lane not in row_lanes: e.pop("provider_max_concurrency")
        except sqlite3.Error:
            pass
    # STATUS rows cover an installation before telemetry has ingested the job; same job id dedupes both.
    if hasattr(env, "sw"):
        try:
            for r in env.sw.status_rows(max(1.0, float(cfg.get("landed_hours") or 24))):
                if len(r) > 3 and r[1] in entries and r[2] not in ("", "-"):
                    if r[3] == "ok": add(r[1], "fin", str(r[2]))
        except Exception as exc: logging.getLogger(__name__).debug("status rows read failed: %s", type(exc).__name__)
    for lane, events in ev.items():
        e = entries[lane]
        cooldown = float(cfg.get("reversal_s") or 0)
        for ts, kind, _key in sorted(events, key=lambda x: (x[0], 0 if x[1] == "err" else 1)):
            if kind in ("fin", "land"):
                e["pending"] = int(e.get("pending") or 0) + 1
                while e["pending"] > 0 and ts - float(e.get("last_up") or 0) >= cooldown:
                    e["mult"] = cap_mult_up(e["mult"]); e["pending"] -= 1; e["last_up"] = ts
            else:
                e["mult"] = cap_mult_down(e["mult"]); e["pending"] = 0; e["last_up"] = ts
        for k, store in (("fin", "seen_fin"), ("land", "seen_land"), ("err", "seen_err")):
            e[store] = sorted(seen[lane][k])[-300:]
    for lane, e in entries.items():   # queued growth from a burst waits its cooldown
        cooldown = float(cfg.get("reversal_s") or 0)
        while int(e.get("pending") or 0) > 0 and now - float(e.get("last_up") or 0) >= cooldown:
            e["mult"] = cap_mult_up(e["mult"]); e["pending"] = int(e["pending"]) - 1; e["last_up"] = now
        if e["base"] > 0 and cap_from_mult(e["base"], e["mult"]) <= 0 and now - float(e.get("last_up") or 0) >= cooldown:
            e["mult"] = 1.0 / e["base"]; e["last_up"] = now   # zeroed by 429s and quiet: one job tests it back, as a zeroed lane does
    return entries


def lane_facts(st, R, cfg, now, waiting, stuck, *, env):
    """What allocator.allocate needs to know about each lane it may move: not a fallback, boosted or out-of-bounds one; a paid lane only when it is off (out of quota/held) so its slots can move to lanes with room."""
    L, B = R["lanes"], R.get("bounds", {})
    runmod, jload = env.swarm_run, env.jload
    names = [n for n, v in L.items() if B.get(n, [0, 0])[1] and not (v.get("fallback") or runmod.boost_of(v, now))]
    holds, view = jload(env.ROOT / "pauses.json", {}).get("holds", {}), jload(env.ROOT / "live/idle_lanes.json", {})
    behind, rows1, rows2 = jload(env.ROOT / "LAND_DEGRADED.json", {}), list(env.sw.status_rows(1)), list(env.sw.status_rows(2))
    zeroed, never_park = set(st.get("zeroed", ())), settings.get("tick.never_park", R)
    lane_of = {r[2]: r[1] for r in env.sw.status_rows(6) if len(r) > 3}
    busy = collections.Counter(lane_of.get(p.stem) for p in (env.ROOT / "taken").glob("*.md"))
    started = {r[1] for r in rows2 if len(r) > 3 and r[3] == "start" and (env.sr.row_stamp(r)[0] or 0) > now - cfg["idle_s"]}
    since = _iso(now - cfg["reversal_s"])
    last = {p[1]: (p[0], int(p[2]), int(p[3])) for l in env.read(env.ROOT / "POOL_TUNE.tsv").splitlines()[1:] if len(p := l.split("\t")) > 4 and p[0] >= since}
    landed = {}
    if env.telemetry_file(env.ROOT).exists():
        with contextlib.closing(env.tele().connect(ro=True)) as con:
            landed = dict(con.execute("SELECT lane, avg(coalesce(landed,0)=1) FROM jobs WHERE ended>=? AND coalesce(brief_type,'')!='review' AND job NOT LIKE 'rv%' GROUP BY lane",
                                      (_iso(now - cfg["landed_hours"] * 3600),)))
    facts, spikes = {}, spiking(names, env=env)
    for n in names:
        v, (lo, hi) = L[n], B[n]; cap, why = v.get("cap") or 0, view.get(n, {}).get("why", "")
        ok, done = env.sw.lane_rate(rows2, n); at, was, to = last.get(n, ("", 0, 0))
        tried = not was and to and not any(r[1] == n and r[3] == "ok" and r[-1] >= at for r in rows2 if len(r) > 3)   # it came back with one slot: no job has ended ok yet
        off = ("parked after provider failures" if n in st.get("provider_park", {})
               else "set to 0 outside the rebalancer" if not cap and n not in zeroed and n not in never_park   # `swarm caps` or a config edit: stays off
               else "held by its provider" if env.routing.lane_held(holds, n, v, now) and not runmod.live_ok(n)
               else "quota used up" if runmod.used_up(v, n) else why if why.startswith(("held", "paid stop")) else "")
        if env.is_paid(n, v) and not off: continue   # a healthy payg lane keeps its share; an out-of-quota one lends its slots below
        # why it must not grow: success counts the whole lane below half, and below 80% only what telemetry blames on the provider
        stay = ("one job tests it first" if tried else "behind on landing" if n in behind else f"{ok}/{done} success 2h" if done >= MIN_JOBS and ok * 2 < done
                else "" if off else rate_cut(*cap_rate(rows1, n, env=env), _waits(rows1, n, env), *cap_rate(rows2, n, env=env)) or slowed(n, env=env) or "")
        if n in spikes and not off:
            stay = stay or spikes[n]
            if to >= was: hi = min(hi, max(1, cap - max(1, cap // 3)))   # gives up a third, once per reversal_s
        prov = _as_int(v["provider_max_concurrency"], hi) if v.get("provider_max_concurrency") is not None else None
        facts[n] = Lane(cap, min(lo, cap) if tried else lo, max(lo, min(hi, cfg["ceiling"], _onset(n, env) or hi)), off, stay, stuck and busy[n] < cap and n not in started,
                        waiting and busy[n] >= cap, quota_ahead(R, n, now, cfg["stale_s"], env=env), landed.get(n, 0), v.get("plan_usd") or 0,
                        runmod.LANES[n][2] if n in runmod.LANES else False, (to > was) - (to < was), active=busy[n], provider_max_concurrency=prov)
    return facts


def conf(R):
    """The rebalance.* settings of config R."""
    return {k: settings.get(f"rebalance.{k}", R) for k in ("live", "ceiling", "band", "moves", "reversal_s", "stale_s", "landed_hours", "idle_s")}


def _off_now(n, v, st, now, *, env):
    """Whether a lane excluded from lane_facts is still off because of a park, provider hold, spent quota or idle view."""
    if n in st.get("provider_park", {}): return True
    holds = env.jload(env.ROOT / "pauses.json", {}).get("holds", {})
    if env.routing.lane_held(holds, n, v, now) and not env.swarm_run.live_ok(n): return True
    if env.swarm_run.used_up(v, n): return True
    why = env.jload(env.ROOT / "live/idle_lanes.json", {}).get(n, {}).get("why", "")
    return why.startswith(("held", "paid stop"))


def rebalance(st, now=None, *, env):
    """The only code that moves shares; until config rebalance.live is true it only logs to REBALANCE.tsv what it would do beside what is."""
    now = _now(now); R = env.sw.load(); cfg = conf(R)
    try: age = now - (env.ROOT / "live/idle_lanes.json").stat().st_mtime
    except OSError: age = None
    if age is None or age > 600: return ""   # the runner is down or restarting: its view of the lanes is old
    queue = list((env.ROOT / "queue").glob("*.md")); briefs = [env.read(f) for f in queue]
    try: stuck = any(f.stat().st_mtime < now - cfg["idle_s"] for f in queue)
    except OSError: stuck = False   # one was taken meanwhile
    facts = lane_facts(st, R, cfg, now, bool(briefs), stuck, env=env)
    if not facts or not (R.get("schedule") or {}).get("total"): return ""
    entries, restored = {}, {}
    if cfg["live"] and not env.DRY:
        entries = cap_events(st, R, now, cfg, env=env)
        for n, e in entries.items():
            if n not in facts:
                v = R["lanes"].get(n)
                if v and e.get("lent") and not _as_int(v.get("cap"), 0) and env.is_paid(n, v) and not _off_now(n, v, st, now, env=env):
                    back = max(1, _as_int(round(float(e.get("base") or 0)), 0))
                    v["cap"] = back
                    restored[n] = (0, back, "paid lane back after quota/hold")
                continue
            x = facts[n]
            learned = e.get("provider_max_concurrency")
            cfglim = x.provider_max_concurrency
            lim = cfglim if cfglim is not None else (int(learned) if learned is not None else None)
            hi = x.hi if lim is None else min(x.hi, lim)
            desired = 0 if x.off else cap_from_mult(e.get("base", x.cap), e.get("mult", 1.0), hi)
            off = x.off or ("cap_mult at 0" if desired <= 0 and e.get("base", 0) > 0 else "")
            lo = min(x.lo, desired) if float(e.get("mult", 1.0)) < 1 else x.lo
            e["desired"] = desired
            facts[n] = replace(x, cap=desired, lo=lo, off=off, hi=hi)
    total = cap_total(R, facts)
    private = any("\nprivacy: private" in t or not env.swarm_run.public_brief(t.split("\n", 1)[0].removeprefix("cwd:").strip(), t) for t in briefs)
    orig = {n: _as_int(R["lanes"][n].get("cap", 0), 0) for n in facts}
    caps, why, unplaced = allocate(facts, total, cfg["band"], cfg["moves"], private, max_cap=cfg["ceiling"])
    new = {n: (c, why.get(n, "")) for n, c in caps.items() if c != orig.get(n)}
    changes = {**new, **{n: (c, w) for n, (_o, c, w) in restored.items()}}
    old_cap = {**orig, **{n: o for n, (o, _c, _w) in restored.items()}}
    moves = _moves_line({n: (old_cap[n], c, w) for n, (c, w) in changes.items()})
    held = "; ".join([f"{n} cannot grow: {x.stay or 'no fresh quota reading'}" for n, x in facts.items() if not x.off and (x.stay or x.ahead is None)]
                     + [f"{unplaced} slots unplaced: every lane that can work is at its upper bound"] * (unplaced > 0))
    if env.DRY: return ""
    said = [moves, held] == st.get("rebalance")
    st["rebalance"] = [moves, held]
    if cfg["live"]:   # a lane it closed itself comes back by itself; any other 0 stays
        st["zeroed"] = sorted({n for n in st.get("zeroed", ()) if n in facts and not caps[n]} | {n for n, (c, _) in new.items() if not c})
        if changes: env.save_caps({n: (old_cap[n], c, w) for n, (c, w) in changes.items()})
        for n, e in entries.items():
            if n in restored:
                e.update(mult=1.0, base=float(restored[n][1]), applied=restored[n][1], last_up=0.0, pending=0)
                e.pop("lent", None)
            elif n in caps and n in facts:
                e["applied"] = caps[n]
                if caps[n] != e.pop("desired", caps[n]) and caps[n] > 0:   # the allocator moved this share beyond cap_mult
                    e["base"] = caps[n] / (e.get("mult", 1.0) or 1.0)
                elif caps[n] == 0 and "cap_mult at 0" not in facts[n].off and facts[n].off not in ("held by its provider", "quota used up"):
                    e["base"] = 0.0
                if caps[n] == 0 and env.is_paid(n, R["lanes"][n]) and e.get("base", 0) > 0:
                    e["lent"] = True
    if said: return moves if changes and cfg["live"] else ""
    with open(env.ROOT / "REBALANCE.tsv", "a") as fh:
        if fh.tell() == 0: fh.write("ts\tlive\ttotal\tcaps now\tmoves\tnotes\n")
        fh.write("\t".join([_iso(now), str(cfg["live"]), str(total), " ".join(f"{n}={x.cap}" for n, x in facts.items()), moves, held]) + "\n")
    return moves if changes and cfg["live"] else ""


def save_caps(new, ts=None, *, env):
    """Write {lane: (old, new, reason)} to the config file, POOL_TUNE.tsv and telemetry."""
    from swarm.core.config import rebal_save
    with rebal_save(new):   # a cap cut below a lane's lower bound while it backs off stays cut
        env.sw.save_routing(lambda r: [r["lanes"][k].__setitem__("cap", c) for k, (_, c, _w) in new.items()])
    ts = ts or time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    with open(env.ROOT / "POOL_TUNE.tsv", "a") as fh:
        if fh.tell() == 0: fh.write("ts\tlane\told\tnew\treason\n")
        fh.writelines(f"{ts}\t{k}\t{o}\t{c}\t{w}\n" for k, (o, c, w) in new.items())
    try: [env.tele().log_tune(k, o, c, w, ts) for k, (o, c, w) in new.items()]
    except Exception as exc: logging.getLogger(__name__).debug("telemetry tune log failed: %s", type(exc).__name__)


TUNE_KEYS = ("pool_tune", "knob", "pool_base", "provider_park", "provider_park_after", "routing", "cap_mult")


def lift_holds(st, now=None, *, env):
    """A quota meter or a 403 is only believed after a live call fails too: mark each held lane that answers, so the runner takes it up again."""
    env.sync_docs(st)
    R = env.sw.load(); L, B = R["lanes"], R.get("bounds", {})
    rows2 = list(env.sw.status_rows(2))
    meter_bad = [n for n in settings.get("tick.meter_lanes", R) if n in B and env.run(sys.executable, "-c", f"import sys; from swarm.app import runner; sys.exit(0 if runner().devin_ok({n!r}) else 1)", cwd=SRC)[0] != 0]
    never_park = settings.get("tick.never_park", R)
    answers = ask_held(st, [n for n in B if n in L and (_waits(rows2, n, env) or (n in meter_bad) or (n in never_park and not L[n]["cap"]))], env=env)
    out = []
    for lane in B:
        if lane not in answers: continue
        if not env.DRY: (env.ROOT / "live").mkdir(exist_ok=True); (env.ROOT / "live" / lane).touch()
        out.append(f"{lane} doctor ok: pause/meter hold lifted")
    if not env.DRY: st["pool_tune"] = _now(now)
    return "; ".join(out)


def _below_floor(env):
    """True while the queue sits under the queue_low_wake floor (10), so the fill duties ride the tune pass too."""
    try:
        return int(env.queued_count()) < settings.QUEUE_LOW_N
    except Exception:
        return False


def _below_target(env):
    """True while the queue holds under about two hours of work (queue_target), so the fill duties ride the tune pass too:
    at the live drain rate a queue between the 10-brief floor and the target empties in minutes, long before the 30-min tick."""
    try:
        R = env.sw.load()
        q = int(env.queued_count())
        t = int(env.queue_target(R, env=env))
        return q < t
    except Exception:
        return _below_floor(env)


def tune(*, env):
    """`swarm ops --tune`: parks and restores, then the rebalancer; held lanes are asked once an hour.

    Refill rides every pass (the 5-min timer), not only the full one: at the live drain rate a full
    queue empties in minutes, long before the 30-min tick's refill would run again. Below about two
    hours of work (queue_target) the fill duties (supply, standing_fill) ride the same pass too, so
    rows that ran out cannot leave the queue low until the next long tick (ASKS 989 never-empty, ASKS 920 rate)."""
    with open(env.ROOT / ".tune.lock", "w") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError: return
        ops, f = env.jload(env.ROOT / "ops_state.json", {}), "tune_state.json"
        st = env.jload(env.ROOT / f, None) or {k: ops[k] for k in TUNE_KEYS if k in ops}
        full = time.time() - st.get("pool_tune", 0) >= (1800 if env.queue_wait_min() > 30 else 3600)
        if full: st["exceptions"] = []   # kept between full passes, so the slower long tick reports them
        duties = [env.paid_guard, env.heartbeat, env.provider_park, env.refill_tune] + ([env.lift_holds] if full else [])
        for duty in duties:
            if line := env.guard_duty(st, duty): env.log_line(duty.__name__, line)
            st["exceptions"] = list(dict.fromkeys(st.get("exceptions", [])))   # kept over many passes: each once
            env.put(f, json.dumps(st))
        if _below_target(env) or _below_floor(env):   # ASKS 989/920: below ~two hours of work the fill duties source further real work on this pass too, not only under the 10-brief floor, so a drain that empties the queue in minutes cannot leave it low until the next long tick
            off = set(settings.get("ops.duties_off") or [])
            for duty in [d for d in (getattr(env, "supply", None), getattr(env, "standing_fill", None)) if d is not None and d.__name__ not in off]:
                if line := env.guard_duty(st, duty): env.log_line(duty.__name__, line)
                st["exceptions"] = list(dict.fromkeys(st.get("exceptions", [])))
                env.put(f, json.dumps(st))
        if line := env.guard_duty(st, env.rebalance): env.log_line(env.rebalance.__name__, line)
        st["exceptions"] = list(dict.fromkeys(st.get("exceptions", [])))
        env.put(f, json.dumps(st))


def set_caps(root, conf, asked, save):
    """`swarm caps [lane=N ...]`: show the lane caps, or set them by hand inside their bounds; `save(mutate)` writes the config."""
    pairs = dict(x.partition("=")[::2] for x in asked); L = conf["lanes"]; B = conf.get("bounds") or {}
    if not pairs: print("caps: " + ", ".join(f"{k}={v['cap']}" for k, v in L.items())); return
    bad = [k for k, v in pairs.items() if k not in L or not v.isdigit()]
    if bad:
        print(f"caps: bad pair(s) {bad}; use lane=N with lane in {', '.join(L)}", file=sys.stderr)
        raise SystemExit(2)
    pairs = {k: str(max(int(B[k][0]), min(int(B[k][1]), int(v)))) if k in B and int(v) else v for k, v in pairs.items()}
    def mut(r):
        for k, v in pairs.items(): r["lanes"][k]["cap"] = int(v)
    save(mut)
    with open(root / "POOL_TUNE.tsv", "a") as fh:
        fh.writelines(f"{time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime())}\t{k}\t{L[k].get('cap') or 0}\t{v}\tby hand\n" for k, v in pairs.items())
    print("applies within 10 s, no restart; the balancer may move it again after an hour (a lasting limit: bounds in the config file)"); print("caps set: " + ", ".join(f"{k}={v}" for k, v in pairs.items()))
