"""Public telemetry export: provider/model/thinking/speed settings (fast, boost, where_run, speed_basis) detail plus one roll-up per provider; no ids, repos, paths, quotas or accounts leave it."""
import collections, datetime as dt, json, pathlib, re, statistics

from swarm.core import settings as _settings, telemetry_parse as _tp, telemetry_schema as _tschema, telemetry_views as _tv

_T = None   # telemetry.py's globals, set once when it loads

_EXPORT_PERIOD_H = {"day": 24, "week": 168, "month": 720, "year": 8760}

def _export_provider(provider, lane=None):
    """Public provider name: the lane's entry in telemetry.export_names, else its provider."""
    return _settings.get("telemetry.export_names").get(lane) or str(provider or "unknown")

def _safe_label(v):
    if v is None: return None
    s = str(v).strip()
    if not s or s in ("-", "unknown"): return None
    if re.search(r"(?i)(?:^/|^~/|\\|/home/|/tmp/|/root/|/users/|[a-z]:\\)", s) or _tp.KEY_RE.search(s): return None
    return _tp.scrub(s)

def _cost_class(r):
    src, bill = r.get("cost_source"), r.get("billing")
    if src in ("reported", "estimated"): return "metered"
    if src == "plan" or bill == "plan": return "plan"
    if src == "free" or bill == "free": return "free"
    return "metered" if bill in ("payg", "promo") else "list" if r.get("list_usd") is not None else "unknown"

def _export_cost(rows, good, provider, plan_fee, provider_plan_jobs, rollup):
    """(cents_per_good_job, basis, null_reason). Missing is null with a reason; free is the one real zero."""
    if good == 0: return None, None, "no good jobs"
    cats = collections.Counter(_cost_class(r) for r in rows)
    if cats["unknown"]:
        return None, None, f"cost not recorded for {cats['unknown']} jobs"
    fee, plan_jobs = plan_fee.get(provider), cats["plan"]
    share = lambda: fee if rollup else fee * plan_jobs / max(1, provider_plan_jobs.get(provider, plan_jobs))
    def list_price():
        lists = [r.get("list_usd") for r in rows]
        if all(x is not None for x in lists): return round(100.0 * sum(float(x) for x in lists) / good, 4), "list price"
    if cats["metered"]:
        met = [r for r in rows if _cost_class(r) == "metered"]
        if missing := sum(1 for r in met if r.get("cost_usd") is None): return None, None, f"metered cost missing for {missing} jobs"
        total = sum(float(r["cost_usd"]) for r in met if r.get("cost_usd") is not None) + (share() if plan_jobs and fee else 0)
        return round(100.0 * total / good, 4), "metered", None
    if plan_jobs:
        if fee: return round(100.0 * share() / good, 4), "plan share", None
        if lp := list_price(): return lp[0], lp[1], None
        return None, None, "no plan price in lane history"
    if cats["list"]:
        if lp := list_price(): return lp[0], lp[1], None
        return None, None, "list price missing for some jobs"
    if cats["free"] == len(rows): return 0.0, "free", None
    return None, None, "no cost basis recorded"

def _summarize_export(rows, provider, hours, plan_fee, provider_plan_jobs, rollup=False):
    jobs = len(rows)
    good = sum(1 for r in rows if r.get("sx") == 1)
    nonrestart = sum(1 for r in rows if r.get("sx") is not None)
    landed = sum(1 for r in rows if r.get("landed") == 1)
    run_s = [float(r["run_s"]) for r in rows if r.get("run_s") is not None]
    run_h = sum(run_s) / 3600.0 if run_s else None
    reasons = {}
    def miss(k, why): reasons[k] = why; return None
    success_pct = round(100.0 * good / nonrestart, 2) if nonrestart else miss("success_pct", "no non-restart jobs")
    wtps = [float(r["write_tps"]) for r in rows if r.get("write_tps") is not None]
    ttfts = [float(r["ttft_s"]) for r in rows if r.get("ttft_s") is not None]
    median_write_tps = round(statistics.median(wtps), 2) if wtps else miss("median_write_tps", "no write-speed rows")
    median_ttft_s = round(statistics.median(ttfts), 3) if ttfts else miss("median_ttft_s", "no first-part timings")
    if not jobs:
        for k in ("jobs_per_hour_avg", "jobs_per_hour_peak", "good_per_running_hour", "median_tps", "median_minutes", "cents_per_good_job", "cost_basis"):
            miss(k, "no jobs in window")
        avg = peak = gph = med_tps = med_min = cents = basis = med_tps_runs = med_tps_basis = None
    else:
        avg = round(jobs / float(hours), 3) if hours else miss("jobs_per_hour_avg", "window hours is zero")
        peak = max(collections.Counter(str(r.get("ended") or "")[:13] for r in rows).values())
        gph = round(good / run_h, 2) if run_h else miss("good_per_running_hour", "no run time recorded")
        net = [float(r["net_tok_s"]) for r in rows if r.get("net_tok_s") is not None]
        speeds = net or [float(r["tok_s"]) for r in rows if r.get("tok_s") is not None]
        if speeds: med_tps = round(statistics.median(speeds), 2); med_tps_runs = len(speeds); med_tps_basis = "msg_net" if net else "all_speed_bases"
        else: med_tps = miss("median_tps", "no speed rows"); med_tps_runs = med_tps_basis = None
        med_min = round(statistics.median(run_s) / 60.0, 2) if run_s else miss("median_minutes", "no run time recorded")
        cents, basis, why = _export_cost(rows, good, provider, plan_fee, provider_plan_jobs, rollup)
        if cents is None: miss("cents_per_good_job", why); miss("cost_basis", why)
    if med_tps is None: reasons["median_tps_runs"] = reasons["median_tps_basis"] = "no speed rows"
    mix = {k: 0 for k in ("build", "review", "scan", "plan")}; mix.update(collections.Counter(r.get("brief_type") or "other" for r in rows))
    return dict(jobs=jobs, good_jobs=good, success_pct=success_pct, landed=landed, good_per_running_hour=gph,
                jobs_per_hour_avg=avg, jobs_per_hour_peak=peak, median_tps=med_tps, median_tps_runs=med_tps_runs,
                median_tps_basis=med_tps_basis, median_write_tps=median_write_tps, median_ttft_s=median_ttft_s,
                median_minutes=med_min, cents_per_good_job=cents, cost_basis=basis, job_mix=mix, null_reasons=reasons)

def export(hours=48, out=None, root=None, db=None, now=None):
    """JSON export for the public article (default 48 h): one row per provider+model+thinking+speed settings (fast, boost, where_run, speed_basis) and one provider roll-up."""
    path = pathlib.Path(db) if db else _T["db_path"](root or _T["ROOT"])
    if not path.exists(): raise FileNotFoundError(str(path))
    con = _T["connect"](ro=True, path=path)   # read-only: export never migrates or writes the live db
    try:
        now = now or dt.datetime.now(dt.timezone.utc)
        hours = int(hours)
        if hours < 1: raise ValueError("hours must be >= 1")
        since = now - dt.timedelta(hours=hours)
        cur = con.execute(f"WITH v_attempts_all AS ({_tschema.V_ATTEMPTS_ALL}) SELECT * FROM v_attempts_all WHERE ended>=? AND ended<=?", (_tp.iso(since), _tp.iso(now)))
        names = [d[0] for d in cur.description]
        raw = [dict(zip(names, r)) for r in cur.fetchall()]
        lanes = _T["_cfg_lanes"]()
        def row_provider(r):
            p = _export_provider(r.get("provider"), r.get("lane"))
            if (not p or p == "unknown") and r.get("lane") in lanes:
                p = _export_provider(_tv.provider_of(r["lane"], lanes[r["lane"]], r.get("provider_key")), r["lane"])
            return p
        norm = []
        for r in raw:
            mk = _tv.model_key(r.get("model_res")) if r.get("model_res") and _tv.model_key(r["model_res"]) != "alias:auto" else (r["model"] if r.get("model") not in (None, "", "unknown", "alias:auto") else None)
            th = None if r.get("effort") in (None, "", "default") else r["effort"]
            norm.append({**r, "provider": row_provider(r), "model": mk, "thinking": th,
                         "fast": None if r.get("fast") is None else bool(r["fast"]), "boost": None if r.get("boost") is None else bool(r["boost"])})
        providers = {r["provider"] for r in norm}
        plan_fee = collections.defaultdict(float); seen = set()
        def add_fee(prov, usd, per):
            key = (prov, round(float(usd), 6), str(per or "month"))
            if key in seen: return
            seen.add(key); plan_fee[prov] += float(usd) * hours / _EXPORT_PERIOD_H.get(str(per or "month"), 720)
        for lane, pk, usd, per in con.execute("SELECT h.lane, h.provider_key, h.plan_usd, h.plan_period FROM lane_hist h WHERE h.plan_usd>0 AND h.ts=(SELECT max(ts) FROM lane_hist x WHERE x.lane=h.lane AND x.plan_usd>0)"):
            add_fee(_export_provider(pk, lane), usd, per)
        for lane, L in lanes.items():
            prov = _export_provider(_tv.provider_of(lane, L), lane)
            providers.add(prov)
            if L.get("plan_usd") and L.get("plan_period"):
                add_fee(prov, L["plan_usd"], L["plan_period"])
        provider_plan_jobs = collections.Counter(r["provider"] for r in norm if _cost_class(r) == "plan")
        window = {"hours": hours, "since": _tp.iso(since), "until": _tp.iso(now)}
        as_of = _tp.iso(now)
        clean = lambda v: _safe_label(v) if isinstance(v, str) else v
        def make_row(rs, prov, model=None, th=None, fast=None, boost=None, where_run=None, speed_basis=None, rollup=False):
            pv, md, tt, wr, sb = clean(prov), clean(model), clean(th), clean(where_run), clean(speed_basis)
            s = _summarize_export(rs, pv or prov, hours, plan_fee, provider_plan_jobs, rollup=rollup)
            reasons = dict(s.pop("null_reasons"))
            if rollup:
                for k in ("model", "thinking", "fast", "boost", "where_run", "speed_basis"): reasons[k] = "provider roll-up (no single value)"
            else:
                for k, v, why in (("model", md, "model not recorded"), ("thinking", tt, "thinking level not recorded"), ("fast", fast, "fast lever not recorded"), ("boost", boost, "boost lever not recorded"),
                                  ("where_run", wr, "where_run not recorded"), ("speed_basis", sb, "speed basis not recorded")):
                    if v is None: reasons[k] = why
            return dict(provider=pv, model=md, thinking=tt, fast=fast, boost=boost, where_run=wr, speed_basis=sb, rollup=rollup, **s, window=window, as_of=as_of, null_reasons=reasons)
        detail_groups = collections.defaultdict(list)
        for r in norm: detail_groups[(r["provider"], r["model"], r["thinking"], r["fast"], r["boost"], clean(r.get("where_run")), clean(r.get("speed_basis")))].append(r)
        rows_out = [make_row(rs, *k) for k, rs in sorted(detail_groups.items(), key=lambda kv: tuple((x is None, str(x)) for x in kv[0]))]
        rows_out += [make_row([r for r in norm if r["provider"] == prov], prov, rollup=True) for prov in sorted(providers)]
        data = {"window": window, "as_of": as_of, "hours": hours, "rows": rows_out}
        text = json.dumps(data, indent=2, sort_keys=False) + "\n"
        if out: pathlib.Path(out).write_text(text)
        return data
    finally:
        con.close()
