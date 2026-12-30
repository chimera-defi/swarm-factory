"""Scorecard TSVs (LANES, SPEED_SETTINGS, SETTINGS) and STATS.json/STATS.md from the telemetry store."""
from __future__ import annotations

import collections
import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import statistics
import subprocess

from .pulse import lane_quota_rec, parse_costs
from .reports import PLAN_PERIOD_DAYS, PULSE, dict_rows, iso_minute, median, parse_ts, percentile, plan_cost, rows as query_rows

HEAD_COLS, TAIL_COLS = ["day", "lane", "jobs", "ok_pct"], [
        "med_s", "p90_s", "tokens_in", "tokens_out", "med_tps", "cost_usd", "build", "review", "scan", "plan",
        "land_pct", "quota_used", "plan_usd", "tokens_per_plan_dollar", "med_wait_s",
        "go_weekly_used_pct", "go_weekly_remaining_pct", "go_weekly_resets_at", "go_monthly_used_pct",
        "go_monthly_remaining_pct", "go_monthly_resets_at", "go_meter_at", "go_meter_stale"]
SCOLS = ["provider", "model", "brief_type", "effort", "fast", "boost", "where_run", "speed_basis", "n", "med_tok_s", "p90_tok_s", "med_wall_tok_s", "success_pct"]
SUMCOLS = ["win", "lane", "lever", "value", "model", "models", "jobs", "ok_pct", "med_tps", "cost_per_ok", "tokens_per_job"]
SETTINGS_LIMIT = 40

def fmt(v): return "" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)

def build(now=None, lanes=None, con=None, tele=None):
    """Rows (dicts) per lane: every UTC day in the telemetry store, then the 24 h rolling row."""
    T, routing = tele or PULSE["telemetry"], PULSE["routing"]
    now = now or dt.datetime.now(dt.timezone.utc); lanes = lanes if lanes is not None else json.loads(routing.PATH.read_text())["lanes"]
    con = con or T.open_ro()
    since = iso_minute(now - dt.timedelta(hours=24))
    gm = routing.go_meter(T.ROOT / "METERS.md", now=now.timestamp())
    go = {}
    if gm:
        for w in ("weekly", "monthly"):
            go.update({f"go_{w}_used_pct": gm["used"].get(w), f"go_{w}_remaining_pct": gm["remaining"].get(w),
                       f"go_{w}_resets_at": routing.iso_ts(gm["resets"].get(w))})
        go.update(go_meter_at=routing.iso_ts(gm["at"]), go_meter_stale="STALE" if gm["stale"] else "")
    out = []
    for day, where in ((None, "1"), ("24h", f"ended>='{since}'")):
        for row in dict_rows(con, T.agg(where, "substr(ended,1,10)" if day is None else "'24h'")):
            d, lane = row["day"], row["lane"]
            jobs = con.execute(f"SELECT dur_s, wait_s, tps FROM jobs WHERE lane=? AND {'substr(ended,1,10)=?' if day is None else where}",
                               (lane, d) if day is None else (lane,)).fetchall()
            secs, waits, tps = [j[0] for j in jobs if j[0]], [j[1] for j in jobs if j[1] is not None], [j[2] for j in jobs if j[2]]
            row.update(med_s=median(secs), p90_s=percentile(secs, 0.9), med_tps=median(tps), med_wait_s=median(waits))
            ts_lo, ts_hi = (f"{d}T00:00Z", f"{d}T23:59Z") if day is None else (since, "9")
            row["quota_used"] = con.execute("SELECT max(used_frac) FROM meter WHERE lane=? AND ts>=? AND ts<=?", (lane, ts_lo, ts_hi)).fetchone()[0]
            L = lanes.get(lane, {}); usd, per = L.get("plan_usd"), PLAN_PERIOD_DAYS.get(L.get("plan_period", ""))
            toks = (row["tokens_in"] or 0) + (row["tokens_out"] or 0); cost = plan_cost(usd, per, elapsed_days=1.0)[0]
            row.update(plan_usd=usd if usd and per else None, tokens_per_plan_dollar=round(toks / cost) if cost and toks else None, **go)
            out.append(row)
    return out

def _write(path, rows, cols, key=None):
    ordered = sorted(rows, key=key) if key else rows
    path.write_text("\n".join(["\t".join(cols)] + ["\t".join(fmt(r.get(c)) for c in cols) for r in ordered]) + "\n")

def export(path, rows):
    _write(path, rows, [*HEAD_COLS, *PULSE["telemetry"].CAUSES, *TAIL_COLS], key=lambda r: (r["day"] == "24h", r["day"], r["lane"]))

def brief_review_of(T, tid):
    """The review: header value of tid's brief in the telemetry store's checkout (owner: the owner lands it, never auto-merge)."""
    try:
        head = (pathlib.Path(T.ROOT) / "done" / f"{tid}.md").read_text(errors="replace").split("\n\n", 1)[0]
    except OSError:
        return ""
    m = re.search(r"^review:\s*(\w+)", head, re.M)
    return m.group(1) if m else ""


def merged_rate(days=5, tele=None, now=None):
    """Per UTC day: build tasks that ended ok (retries count as one task) and the share merged within 6 h, 24 h and ever, by the merge commit's own time.
    Jobs that have nothing to merge are left out: landing/review helper ids (landhost-, landprep-, rv-) and briefs whose review is the owner's."""
    T = tele or PULSE["telemetry"]; now = (now or dt.datetime.now(dt.timezone.utc)).timestamp()
    base = lambda b: re.sub(r"(-(rq|cont|again|retry))+$", "", b or "")
    helper = lambda b: bool(re.match(r"(landhost|landprep|rv2?-)", b or ""))
    done, shas, merged, by_day = {}, collections.defaultdict(list), {}, collections.defaultdict(list)
    with contextlib.closing(T.open_ro()) as con:
        for b, end in con.execute("SELECT brief_id, ended FROM jobs WHERE success=1 AND brief_type='build' AND ended<>'' ORDER BY ended"):
            bb = base(b)
            if helper(bb) or brief_review_of(T, bb) == "owner": continue
            done.setdefault(bb, parse_ts(end).timestamp())
        for b, repo, sha in con.execute("SELECT brief_id, repo, merge_sha FROM lands WHERE basis='proof' AND merge_sha<>''"): shas[os.path.expanduser(repo or str(T.ROOT))].append((base(b), sha))
    for repo, pairs in shas.items():
        out = subprocess.run(["git", "-C", repo, "log", "--no-walk", "--ignore-missing", "--format=%H %ct", *{s for _b, s in pairs}], capture_output=True, text=True).stdout
        at = [l.split() for l in out.splitlines()]
        for b, sha in pairs:
            if t := next((int(c) for h, c in at if h.startswith(sha)), None): merged[b] = min(merged.get(b, t), t)
    for b, end in done.items(): by_day[dt.datetime.fromtimestamp(end, dt.timezone.utc).date().isoformat()].append((end, merged.get(b)))
    lines = ["day tasks merged_6h merged_24h merged_ever median_h   (* = that window is still open for some tasks)"]
    for day in sorted(by_day)[-days:]:
        tasks = by_day[day]; row = [day, str(len(tasks))]
        for h in (6, 24):
            old = [m is not None and m - end <= h * 3600 for end, m in tasks if now - end >= h * 3600]
            row.append(f"{100 * sum(old) / len(old):.0f}%{'*' if len(old) < len(tasks) else ''}" if old else "-")
        took = [max(0, m - end) / 3600 for end, m in tasks if m]
        lines.append(" ".join([*row, f"{100 * len(took) / len(tasks):.0f}%", f"{statistics.median(took):.1f}" if took else "-"]))
    return "\n".join(lines)

def settings(con=None):
    """The last 24 h of v_speed: tokens/s by provider, model and settings; speed bases are never mixed."""
    con = con or PULSE["telemetry"].open_ro()
    return dict_rows(con, "SELECT " + ", ".join(SCOLS) + " FROM v_speed WHERE win='24h' ORDER BY provider, model, brief_type")

def summary(con=None, limit=SETTINGS_LIMIT):
    """settings_summary rows (24 h and 7 d) for levers that are actually on somewhere: one screen, on and off side by side."""
    con = con or PULSE["telemetry"].open_ro()
    rows = dict_rows(con, "SELECT " + ", ".join(SUMCOLS) + " FROM settings_summary ORDER BY win, lane, lever, value, model")
    active = {(r["win"], r["lane"], r["lever"]) for r in rows if r["value"] != "off"}
    return [r for r in rows if (r["win"], r["lane"], r["lever"]) in active][:limit]

def export_settings(path, rows): _write(path, rows, SCOLS)
def export_summary(path, rows): _write(path, rows, SUMCOLS)

def run(ingest=True, now=None, lanes=None, tele=None):
    T = tele or PULSE["telemetry"]
    n = T.ingest(now, lanes) if ingest else 0
    with contextlib.closing(T.open_ro()) as con:
        rows = build(now, lanes, con, T); export(T.ROOT / "LANES.tsv", rows)
        st = settings(con); export_settings(T.ROOT / "SPEED_SETTINGS.tsv", st)
        sm = summary(con); export_summary(T.ROOT / "SETTINGS.tsv", sm)
    return f"scorecard: {n} jobs in {T.db_path(T.ROOT).name}, {len(rows)} rows -> LANES.tsv, {len(st)} speed rows -> SPEED_SETTINGS.tsv, {len(sm)} lever rows -> SETTINGS.tsv"


# ---------------------------------------------------------------- STATS.json and STATS.md: every provider's 7 days for one cat
DAYS = 7
NOTES = ["success_pct and cost per finished job leave restarts out of the denominator. landed counts a job once, only on its own successful attempt.",
         "tok_s is one average per job, not a per-request peak; rows sharing identical tokens and speed (one session recorded twice) are left out.",
         "plan cost = plan price per plan_period x (quota % at the reading minus % at the lane's first job) over the jobs ended in that plan window up to the reading, not the 7d window (scaled by window days / plan_period days): an estimate. Jobs outside it are unpriced; full_price in STATS.json = the plan's price over all 7d jobs."]
def rnd(v, n=1): return None if v is None else round(v, n)
def per(usd, n): return None if usd is None or not n else round(usd / n, 4)
def speed_of(vals):
    return dict(median=rnd(median(vals)), p90=rnd(percentile(vals, 0.9)), peak=rnd(max(vals)), n=len(vals)) if vals else dict(median=None, p90=None, peak=None, n=0)
def rate(ends):
    if not ends: return dict(avg=None, peak=None, hours=0)
    hours = max(1.0, (max(ends) - min(ends)).total_seconds() / 3600)
    return dict(avg=rnd(len(ends) / hours, 2), peak=max(collections.Counter(e.strftime("%d%H") for e in ends).values()), hours=rnd(hours))
def plan_window(lane, L, meter, first, now, root):
    """(monthly or weekly share of the plan in USD, window start, reading time, label) or (None, ..., why)."""
    w = {x["kind"]: x for x in (meter or {}).get("windows", []) if x.get("used_pct") is not None}
    kind = "monthly" if "monthly" in w else "weekly" if "weekly" in w else None
    if not kind: return None, None, None, "no monthly or weekly quota reading"
    pct, days = w[kind]["used_pct"], 30 if kind == "monthly" else 7
    if not pct: return None, None, None, f"{kind} reading is 0%, so no share can be derived"
    at = w[kind].get("read_at")
    read = dt.datetime.fromtimestamp(at, dt.timezone.utc) if at else now - dt.timedelta(seconds=meter.get("age_s") or 0)
    named = w[kind].get("reset_named") and w[kind].get("reset_at")
    start, base = read - dt.timedelta(days=days), 0.0   # no recorded reset: price one window back
    if named:
        end = dt.datetime.fromtimestamp(w[kind]["reset_at"], dt.timezone.utc); prev = end.replace(day=1) - dt.timedelta(days=1)
        start = prev.replace(day=min(end.day, prev.day)) if kind == "monthly" else end - dt.timedelta(days=days)
    if named and first and first - start > dt.timedelta(days=1):   # the plan was already in use before this lane's first job
        hist = []
        try: lines = (root / "provider_costs.tsv").read_text().splitlines()
        except (OSError, ValueError): lines = []
        for p in (l.split("\t") for l in lines):
            try: val = float(p[3])
            except (IndexError, ValueError): continue
            if p[2] == f"{L.get('gateway')}_{kind}_used_pct" and (t := parse_ts(p[0])) and t >= start: hist.append((abs((t - first).total_seconds()), val))
        if not hist: return None, None, None, "no quota reading at this lane's first job"
        base = min(hist)[1]
    label = f"{kind} {base:g}% -> {pct:g}% used" + ("" if named else ", reset not recorded, jobs of one window back priced")
    period = PLAN_PERIOD_DAYS.get(str(L.get("plan_period") or "month").lower(), 30)
    return L["plan_usd"] * max(0.0, pct - base) / 100 * (days / period), start, read, label
def cost(lane, L, rows, wide, meter, metered, first, now, root):
    """(cost dict, why it is missing). rows: 7d non-restart attempts as (ok, landed, cost_usd, ended); wide: 31d, for plan windows."""
    each_of = lambda usd, rs: dict(zip(("per_finished", "per_success", "per_landed"), (per(usd, n) for n in (len(rs), sum(r[0] for r in rs), sum(r[1] for r in rs)))))
    def out(basis, usd, rs=rows, why=None, **kw):
        each = each_of(usd, rs)
        gaps = {k: why or f"no {k[4:]} job among the priced ones" for k, v in each.items() if v is None}
        return dict(basis=basis, usd=rnd(usd, 2), **each, missing=gaps, **kw), why
    bill = L.get("billing")
    if bill == "free" or PULSE["routing"].is_free_lane(L, lane): return out("free", 0.0)
    if month := L.get("plan_usd"):
        full = dict(month_usd=month, **each_of(month, rows))
        usd, start, read, label = plan_window(lane, L, meter, first, now, root)
        if usd is None: return out("plan share, estimated", None, why=label, full_price=full)
        inside = [r for r in wide if start <= r[3] <= read]
        d = out("plan share, estimated", usd, inside, share=label, priced_jobs=len(inside), unpriced_jobs=sum(not start <= r[3] <= read for r in rows), priced_period=f"{iso_minute(min((r[3] for r in inside), default=read))} to {iso_minute(read)}", full_price=full)
        return d if inside else out("plan share, estimated", None, why="no job between the window start and the reading", full_price=full)
    if metered is not None: return out("provider meter, 7d spend, measured", metered)
    have = [r for r in rows if r[2] is not None]
    if not have or not (bill in ("payg", "promo") or L.get("price_in") or L.get("tool") == "claude" or any(r[2] > 0 for r in have)):
        return None, "no finished jobs" if not rows else "no price, plan or recorded spend for this lane"
    basis = "Claude subscription, list-price estimate, not cash" if L.get("tool") == "claude" else "promo credit, not cash" if bill == "promo" else "recorded per-job spend"
    return out(basis, sum(r[2] for r in have), have, coverage=f"{len(have)}/{len(rows)} jobs have a cost")
def stats_build(root=None, cfg=None, now=None):
    T, routing = PULSE["telemetry"], PULSE["routing"]
    root = pathlib.Path(root or PULSE["ROOT"]); cfg = cfg or routing.load(); now = now or dt.datetime.now(dt.timezone.utc); LC = cfg.get("lanes", {}); since = iso_minute(now - dt.timedelta(days=DAYS))
    with contextlib.closing(T.open_ro(root=root)) as con:
        wide = query_rows(con, f"SELECT lane, job, coalesce({T.success_sql()},0), landed, cost_usd, tps, tokens_in, tokens_out, ended, fail_cause FROM jobs WHERE ended>=? AND ended<=?", (iso_minute(now - dt.timedelta(days=31)), iso_minute(now)))
        rows = [r for r in wide if r[8] >= since]
        first = dict(query_rows(con, "SELECT lane, min(ended) FROM jobs GROUP BY lane"))
        claude_sessions = query_rows(con, "SELECT coalesce(sum(cost_usd),0) FROM claude_usage_proj WHERE day>? AND day<=?", (since[:10], iso_minute(now)[:10]), default=[(None,)])[0][0]
        daycosts = {}
        for ln, d, n, usd, ld, lusd in con.execute("SELECT lane, substr(ended,1,10), count(*), sum(coalesce(cost_usd,0)), sum(coalesce(landed,0)), sum(CASE WHEN coalesce(landed,0)=1 THEN coalesce(cost_usd,0) ELSE 0 END) FROM jobs WHERE ended>=? AND ended<=? GROUP BY 1,2", (since, iso_minute(now))):
            daycosts.setdefault(ln, {})[d] = dict(jobs=n, cost_usd=rnd(usd, 4), cost_per_job=rnd(usd / n, 4) if n else None,
                                                  landed=ld, landed_cost_usd=rnd(lusd, 4), cost_per_landed=rnd(lusd / ld, 4) if ld else None)
    dup = collections.Counter((r[0], r[6], r[7], r[5]) for r in rows if r[2] and r[9] != "restart" and r[5] is not None and r[7])
    costs, providers = parse_costs(root), []
    timed = lambda rs: [r[5] for r in rs if r[2] and r[9] != "restart" and r[5] is not None and dup[(r[0], r[6], r[7], r[5])] < 2]
    ends = lambda rs: [t for r in rs if (t := parse_ts(r[8]))]
    def attempted(rs):
        seen, out = set(), []
        for r in rs:
            land = bool(r[2] and r[3] and r[1] not in seen); seen.update([r[1]] if land else []); out.append((bool(r[2]), land, r[4], parse_ts(r[8])))
        return out
    reads = routing.quota_readings(root, cfg, now.timestamp())
    for lane in sorted(set(LC) | set(first)):
        L = LC.get(lane, {}); rs = [r for r in rows if r[0] == lane]; real = [r for r in rs if r[9] != "restart"]
        span = attempted([r for r in wide if r[0] == lane and r[9] != "restart"])
        paid = attempted(real)
        m = lane_quota_rec(root, cfg, lane, now) if lane in LC else None
        if m:
            wr = {w["kind"]: w for w in (reads.get(lane) or {}).get("windows", [])}
            for w in m.get("windows", []):
                if (rw := wr.get(w["kind"])) and rw.get("read_at") is not None: w["read_at"] = rw["read_at"]
        ok = sum(p[0] for p in paid); sp = speed_of(timed(rs))
        c, why_c = cost(lane, L, paid, span, m, costs.get((lane, "spend_7d_usd"), (None, None))[1], parse_ts(first.get(lane)), now, root)
        quota = None if not m or m.get("used_pct") is None else dict(used_pct={w["kind"]: w["used_pct"] for w in m["windows"] if w["used_pct"] is not None}, reading_age_h=rnd(m["age_s"] / 3600) if m.get("age_s") is not None else None, source=m.get("source"))
        row = dict(provider=lane, cap=L.get("cap"), privacy=L.get("privacy"), jobs=len(rs), finished=len(real), successful=ok, success_pct=rnd(100 * ok / len(real)) if real else None,
                   landed=sum(p[1] for p in paid), tok_s=sp, jobs_per_hour=rate(ends(rs)), quota=quota, cost=c, cost_day=daycosts.get(lane, {}),
                   **({"claude_sessions_usd_7d": rnd(claude_sessions, 2)} if L.get("gateway") == "claude" or L.get("tool") == "claude" else {}))
        none = "no jobs in the window" if not rs else None
        missing = dict(privacy=None if L.get("privacy") else "not in the routing config", cap=None if "cap" in L else "not in the routing config", success_pct=None if real else none or "only restarts",
                       tok_s=None if sp["n"] else none or "no successful job recorded a speed", jobs_per_hour=none, quota=None if quota else "no quota reading" if lane in LC else "not in the routing config", cost=why_c)
        providers.append(dict(row, missing={k: v for k, v in missing.items() if v}))
    return dict(as_of=iso_minute(now), window=f"{since} to {iso_minute(now)}", data_from=min((r[8] for r in rows), default=None), data_through=max((r[8] for r in rows), default=None),
                fleet=dict(jobs=len(rows), jobs_per_hour=rate(ends(rows)), tok_s=speed_of(timed(rows)), agent37_box_spend_7d_usd=costs.get(("agent37", "spend_7d_usd"), (None, None))[1], claude_sessions_usd_7d=rnd(claude_sessions, 2)),
                notes=NOTES, providers=providers)
def stats_markdown(d):
    f = lambda v: "-" if v is None else f"{v:g}"
    fl = d["fleet"]; j, s = fl["jobs_per_hour"], fl["tok_s"]
    out = [f"# Swarm stats as of {d['as_of']}", f"Window {d['window']}; jobs recorded from {d['data_from']} to {d['data_through']}. Fleet: {fl['jobs']} jobs, {f(j['avg'])}/h average, {f(j['peak'])} peak hour; tok/s median {f(s['median'])}, p90 {f(s['p90'])}, peak {f(s['peak'])} (n={s['n']}).",
           "Full detail, full-price plan costs, quota ages and the reason for every gap: STATS.json beside this file.", "",
           "| provider | cap | privacy | jobs | ok % | landed | tok/s med/p90/peak (n) | jobs/h avg/peak | quota used % | $/finished | $/success | $/landed | cost basis |", "|" + "---|" * 13]
    for p in d["providers"]:
        t, h, c = p["tok_s"], p["jobs_per_hour"], p["cost"] or {}
        q = " ".join(f"{k} {v:g}" for k, v in p["quota"]["used_pct"].items()) + f" ({f(p['quota']['reading_age_h'])}h old)" if p["quota"] else "-"
        out.append(f"| {p['provider']} | {f(p['cap'])} | {p['privacy'] or '-'} | {p['jobs']} | {f(p['success_pct'])} | {p['landed']} | {f(t['median'])}/{f(t['p90'])}/{f(t['peak'])} ({t['n']}) | {f(h['avg'])}/{f(h['peak'])} | {q} | {f(c.get('per_finished'))} | {f(c.get('per_success'))} | {f(c.get('per_landed'))} | {', '.join(x for x in (c.get('basis'), c.get('coverage'), c.get('share'), p['missing'].get('cost'), None if p.get('claude_sessions_usd_7d') is None else f"Claude sessions telemetry ${p['claude_sessions_usd_7d']:,.2f} over 7d (claude_usage_proj, all projects)") if x)} |")
    return "\n".join(out + [""] + [f"- {n}" for n in d["notes"]]) + "\n"
def write_stats(root=None, **kw):
    root = pathlib.Path(root or PULSE["ROOT"]); d = stats_build(root, **kw)
    for name, text in (("STATS.json", json.dumps(d, separators=(",", ":")) + "\n"), ("STATS.md", stats_markdown(d))):
        tmp = root / (name + ".tmp"); tmp.write_text(text); os.replace(tmp, root / name)
    return d
