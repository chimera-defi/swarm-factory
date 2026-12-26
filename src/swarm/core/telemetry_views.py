"""Read-only telemetry views and reports: scorecard and digest SELECTs; connections and `_cfg_lanes` are passed by the flat module."""
import collections, datetime as dt, re, sqlite3, statistics

from swarm.core.config import noop_expected
from swarm.core.telemetry_parse import iso

_cfg_lanes = lambda: {}

PROVIDER_KEYS = {"deepseek": "opencode zen", "free": "opencode zen", "hy4free": "opencode zen", "mimofree": "opencode zen", "savant": "opencode zen",
    "zen": "opencode zen", "zen-free": "opencode zen", "opencode": "opencode zen", "godeepseek": "opencode go", "savantgo": "opencode go", "opencode-go": "opencode go", "go": "opencode go",
    "gofree": "opencode go", "omp": "omp", "stencil": "omp", "prime": "prime", "primepaid": "prime", "haiku": "claude cli", "claude": "claude cli",
    "claudeapi": "anthropic api", "particle-ai": "hamster", "flyrouter": "flyrouter", **{k: k for k in ("fireworks", "commandcode", "vercel", "opendesign", "devin", "hamster", "subq", "antseed", "grok", "duet-thread")}}

LANE_DEFAULTS = {"prime": {"billing": "free"}, "primepaid": {"billing": "payg"},
                 "subq": {"billing": "payg", "model": "subq-plain"}}

LINEAGE_RULES = (   # (what the model key contains, lineage); PLANS.md "Model lineage", keep in sync
    ("deepseek-v4.1-flash-astra", "unconfirmed"),
    ("deepseek-v4.1-flash", "family=deepseek-v4.1-flash"),
    ("particle-1", "post-trained on DeepSeek V4.1 Flash (Vercel listing)"),
    ("intellect-4", "likely DeepSeek V4 architecture, unconfirmed"),
    ("subq-savant", "unconfirmed"),
    ("swe-2-1-max", "unconfirmed"),
    ("swe-2-1", "unconfirmed"),
    ("alias:auto", "unconfirmed"),
)

RESULTS = ("complete", "waiting", "replaced", "not done")

WAIT_CAUSES = ("quota", "rate_limit", "timeout", "provider_error")

TOKEN_CLASSES = ("build", "rebase", "review")

REQUIRED = ("provider_key", "success", "effort", "head_sha", "tok_in_fresh", "tok_cache_read", "tok_cache_write", "tok_output", "tok_reasoning", "gen_s", "cost_usd")

def success_sql(a="jobs"):
    """SQL expression for the shared success definition (success column, or legacy ok rows in direct inserts)."""
    return f"coalesce({a}.success,{a}.ok)"

def _default(lane, key): return (LANE_DEFAULTS.get(lane) or {}).get(key)

def _lane_cfg(lane, L):
    """Routing lane plus the ruled defaults for lanes that omit billing/model (prime free, prime paid, subq direct)."""
    return {**dict(L or {}), **{k: v for k in ("billing", "model") if not (L or {}).get(k) and (v := _default(lane, k))}}

def _gw(lane, L):
    g = (L or {}).get("gateway"); return f"gw-{lane}" if g is True else g

def provider_of(lane, L=None, raw_provider=None, raw_model=None):
    """Who serves and bills: the lane name first (most specific), then its gateway, then the model prefix."""
    if (lane or "").startswith("api"): return "anthropic api"
    for k in (lane, _gw(lane, L), raw_provider, (raw_model or "").split("/")[0]):
        if p := PROVIDER_KEYS.get(str(k or "").lower()): return p
    return lane if lane not in (None, "", "-") else "unknown"

def model_key(raw):
    """Canonical model name, None for an empty one; a router alias stays 'alias:auto'."""
    s = (raw or "").strip()
    if not s: return None
    low = s.rstrip("/").rsplit("/", 1)[-1].lower()
    if low == "auto" or s.lower() == "alias:auto": return "alias:auto"
    if "deepseek" in low and re.search(r"v4(\.|-|p)1", low) and "flash" in low: return "deepseek-v4.1-flash" + ("-astra" if "astra" in low else "")
    if "subq-savant" in low: return "subq-savant-1.4"
    return low

def lineage_of(model):
    """What is known of a model's lineage (a family, a post-training claim or 'unconfirmed'), never a guess."""
    low = (model_key(model) or (model or "")).strip().lower()
    for k, v in LINEAGE_RULES:
        if k in low: return v
    return "unconfirmed"

def model_of(raw, lane=None, L=None):
    """Canonical model for a job: its raw model, else the lane's configured one, else the lane's ruled default."""
    s = (raw or "").strip() or ((L or {}).get("model") or "").strip() or _default(lane, "model") or ""
    return model_key(s) or "unknown"

def _nochange(ok, success, brief_type, fail_cause):
    return brief_type == "build" and (fail_cause == "noop" or (ok == 1 and success == 0))

def _eff_ok(success, ok, brief_type, fail_cause):
    """Shared success (sw-success-metric): success column/legacy ok, never a no-change build or restart kill."""
    sx = success if success is not None else ok
    return bool(sx) and not _nochange(ok, success, brief_type, fail_cause) and fail_cause != "restart"

def _job_keys(con, lanes):
    """{job: (provider, model)} from the jobs table; the first row of a job wins, lane config is the fallback."""
    out = {}
    try: rows = con.execute("SELECT job, lane, provider_key, coalesce(model_key, model) FROM jobs").fetchall()
    except sqlite3.Error: return out
    for job, lane, prov, model in rows:
        p = prov or provider_of(lane, (lanes or {}).get(lane), raw_model=model)
        out.setdefault(job, (p, model_of(model, lane, (lanes or {}).get(lane))))
    return out

def _p90(xs):
    xs = sorted(x for x in xs if x is not None)
    return xs[min(len(xs) - 1, max(0, int(0.9 * len(xs) + 0.999999) - 1))] if xs else None

def _class_of(job, btype):
    j = job or ""
    return "rebase" if j.startswith(("rb-", "res-", "rbb-")) else "review" if j.startswith("rv") or btype == "review" else "build"

def class_sql(a="jobs"):
    """SQL for _class_of: the same build/rebase/review split, so a token view and the scorecard agree."""
    return (f"CASE WHEN {a}.job LIKE 'rb-%' OR {a}.job LIKE 'res-%' OR {a}.job LIKE 'rbb-%' THEN 'rebase' "
            f"WHEN {a}.job LIKE 'rv%' OR {a}.brief_type='review' THEN 'review' ELSE 'build' END")

def coverage_alarms(con):
    """{lane: line} for lanes with 10+ rows in 24 h where a required column is over 20% null with no reason."""
    out = collections.defaultdict(list)
    for lane, col, n, bad in con.execute(f"SELECT lane, column_name, n, unexplained FROM v_coverage WHERE win='24h' AND n>=10 AND unexplained>0.2*n AND column_name IN {REQUIRED}"):
        out[lane].append(f"{col} {bad}/{n}")
    return {lane: f"telemetry coverage: {lane} null without reason: {', '.join(c)}" for lane, c in out.items()}

def results_split(con, since, until=None, lane=None):
    """{total, by_provider} attempts in exactly one bucket: complete, replaced (a later attempt exists), waiting (restart/quota/rate/timeout/provider), not done."""
    where, args = "j.ended>=?", [since]
    if until: where += " AND j.ended<=?"; args.append(until)
    if lane: where += " AND j.lane=?"; args.append(lane)
    sx = f"CASE WHEN coalesce(j.fail_cause,'')!='restart' THEN {success_sql('j')} END"
    rows = con.execute(f"SELECT coalesce(j.provider_key,'unknown'), j.brief_id, j.attempt_no, {sx}, j.fail_cause FROM jobs j WHERE {where}", args).fetchall()
    last = dict(con.execute("SELECT brief_id, max(coalesce(attempt_no,1)) FROM jobs WHERE brief_id IS NOT NULL GROUP BY brief_id"))
    total, by_provider = collections.Counter(), collections.defaultdict(collections.Counter)
    for prov, brief, no, sx, cause in rows:
        bucket = "complete" if sx == 1 else "replaced" if brief and (no or 1) < last[brief] else "waiting" if sx is None or cause in WAIT_CAUSES else "not done"
        total[bucket] += 1; by_provider[prov][bucket] += 1
    def shape(c): return {k: c.get(k, 0) for k in RESULTS} | {"n": sum(c.values())}
    return {"total": shape(total), "by_provider": {p: shape(c) for p, c in sorted(by_provider.items())}}

def lane_rows(con, now, hours=24):
    """Per-lane fails/tokens table for one window: jobs, ok, FAILED by cause, tokens, ktokens per ok/landed job and token-class shares."""
    cut = iso((now if isinstance(now, dt.datetime) else dt.datetime.fromtimestamp(now, dt.timezone.utc)) - dt.timedelta(hours=hours))
    tot, jc = "coalesce(tokens_in,0)+coalesce(tokens_out,0)", class_sql()
    sif = lambda cond, val="1": f"coalesce(sum(CASE WHEN {cond} THEN {val} ELSE 0 END),0)"
    extra = "".join(f", {sif(f'landed=1 AND ({jc})=\'{c}\'')} landed_{c}, {sif(f'landed=1 AND ({jc})=\'{c}\'', tot)} tok_landed_{c}" for c in TOKEN_CLASSES)
    restart, failed = "ok=0 AND fail_cause='restart'", "ok=0 AND coalesce(fail_cause,'')<>'restart'"
    q = (f"SELECT lane, count(*) jobs, {sif('ok=1')} ok_n, {sif('ok=0')} failed_n, {sif(restart)} restart_kills,"
         f" {sif('1', tot)} tok_all, {sif(failed, tot)} tok_failed, {sif('ok=1', tot)} tok_ok,"
         f" {sif('landed=1')} landed_n, {sif('landed=1', tot)} tok_landed, {sif('tokens_in IS NULL AND tokens_out IS NULL')} notok_n"
         f"{extra} FROM jobs WHERE ended>=? GROUP BY lane")
    cols = ("jobs", "ok_n", "failed_n", "restart_kills", "tok_all", "tok_failed", "tok_ok", "landed_n", "tok_landed", "notok_n")
    cols += tuple(f"{p}_{c}" for c in TOKEN_CLASSES for p in ("landed", "tok_landed"))
    rows = {r[0]: dict(zip(cols, r[1:])) for r in con.execute(q, (cut,)).fetchall()}
    causes = {}
    try:
        for lane, cause, n in con.execute("SELECT lane, coalesce(fail_cause,'other'), count(*) FROM jobs WHERE ok=0 AND ended>=? GROUP BY lane, coalesce(fail_cause,'other')", (cut,)).fetchall():
            causes.setdefault(lane, []).append(f"{cause}:{n}")
    except sqlite3.Error: pass
    try: stopped = dict(con.execute("SELECT lane, count(*) FROM failures WHERE cause='stopped_requeued' AND blame='restart' AND ts>=? GROUP BY lane", (cut,)).fetchall())
    except sqlite3.Error: stopped = {}
    def ktok(tok, n): return (tok / n / 1000.0) if n else None
    out = {}
    for lane, r in rows.items():
        base = max(1, r["jobs"] - r["restart_kills"] - stopped.get(lane, 0))
        r.update(fail_pct=100.0 * (r["failed_n"] - r["restart_kills"]) / base, causes=", ".join(causes.get(lane, [])) or "-",
                 stopped_rq=stopped.get(lane, 0), ktok_ok=ktok(r["tok_ok"], r["ok_n"]), ktok_land=ktok(r["tok_landed"], r["landed_n"]),
                 notok_pct=(100.0 * r["notok_n"] / r["jobs"]) if r["jobs"] else None)
        for c in TOKEN_CLASSES: r[f"ktok_land_{c}"] = ktok(r[f"tok_landed_{c}"], r[f"landed_{c}"])
        out[lane] = r
    for lane, n in stopped.items():
        if lane not in out:
            out[lane] = {**dict.fromkeys(cols, 0), "fail_pct": None, "causes": "-", "stopped_rq": n, "ktok_ok": None, "ktok_land": None, "notok_pct": None, **{f"ktok_land_{c}": None for c in TOKEN_CLASSES}}
    return out

def lane_times_outcome(con, lane, now=None, hours=7 * 24):
    """Per-lane times/outcome block: median+p90 run minutes and wait per build/review/rebase, landed/100b, tokens/landed."""
    now = dt.datetime.now(dt.timezone.utc) if now is None else now
    cut = iso(now - dt.timedelta(hours=hours))
    rows = con.execute(
        "SELECT j.id, j.job, j.brief_type, j.dur_s, j.wait_s, j.ok, j.landed, j.queued, s.boost,"
        " j.tokens_in, j.tokens_out, j.cost_usd FROM jobs j"
        " LEFT JOIN job_settings s ON s.id = j.id WHERE j.lane=? AND j.ended>=?", (lane, cut)).fetchall()
    by, builds = {}, 0
    for jid, job, bt, dur, wait, ok, landed, queued, boost, ti, to, cost in rows:
        c = _class_of(job, bt) + ("-boost" if boost else "")
        d = by.setdefault(c, {"run": [], "wait": [], "n": 0, "landed": 0})
        if ok == 1:
            d["n"] += 1
            if dur is not None: d["run"].append(dur / 60.0)
        if wait is not None: d["wait"].append(wait / 60.0)
        if landed == 1: d["landed"] += 1
        if c in ("build", "build-boost"): builds += 1
    parts = []
    for c in ("build", "review", "rebase", "build-boost", "review-boost", "rebase-boost"):
        d = by.get(c)
        if not d or not d["n"]: continue
        run = sorted(d["run"])
        med, p90 = statistics.median(run) if run else None, run[min(len(run) - 1, int(len(run) * 0.9))] if run else None
        wmed = statistics.median(d["wait"]) if d["wait"] else None
        cell = (f"{c} med {med:.1f}m" if med is not None else f"{c} med -") + (f" p90 {p90:.1f}m" if p90 is not None else " p90 -")
        parts.append(cell + f" n{d['n']}{'*' if len(run) < 5 else ''}" + (f" wait {wmed:.1f}m" if wmed is not None else " wait -"))
    landed_b = sum(by[c]["landed"] for c in ("build", "build-boost") if c in by)
    toks = sum((r[9] or 0) + (r[10] or 0) for r in rows if r[6] == 1)
    parts += [f"landed/100b {100.0 * landed_b / max(1, builds):.0f}",
              f"tok/landed {toks / max(1, landed_b):.0f}" if landed_b else "tok/landed -",
              f"no-token {sum(1 for r in rows if r[9] is None and r[10] is None)}"]
    return " | ".join(parts)


def live_success(con, now=None, days=7, lane=None):
    """Per UTC day, lane, effort and frame arm: job success and landed share, flagged when a day is >=5 pt below its prior 7 days with the 95% diff range below zero."""
    now = now or dt.datetime.now(dt.timezone.utc)
    if not isinstance(now, dt.datetime): now = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    today = now.astimezone(dt.timezone.utc).date()
    shown = [(today - dt.timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    start = (today - dt.timedelta(days=days + 6)).isoformat()
    where, args = "j.ended>=? AND coalesce(j.fail_cause,'')<>'restart'", [start]
    if lane: where += " AND j.lane=?"; args.append(lane)
    has_frame = any(r[0] == "job_settings" for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    join = " LEFT JOIN job_settings s ON s.id=j.id" if has_frame else ""
    frame_expr = "coalesce(nullif(s.frame,''),'off')" if has_frame else "'off'"
    rows = con.execute(f"SELECT substr(j.ended,1,10), j.lane, coalesce(nullif(j.effort,''),'default'), {frame_expr}, "
                       f"{success_sql('j')}, coalesce(j.landed,0) FROM jobs j{join} WHERE {where}", args).fetchall()
    by = collections.defaultdict(lambda: [0, 0, 0])
    for day, ln, eff, frame, sx, landed in rows:
        c = by[(day, ln, eff, frame)]
        c[0] += 1; c[1] += 1 if sx == 1 else 0; c[2] += 1 if landed == 1 else 0
    keys = sorted({(ln, eff, frame) for _d, ln, eff, frame in by})
    z = 1.959963984540054
    out = []
    for ln, eff, frame in keys:
        for day in shown:
            n, ok, landed = by.get((day, ln, eff, frame), (0, 0, 0))
            pn = pok = 0
            d0 = dt.date.fromisoformat(day)
            for back in range(1, 8):
                c = by.get(((d0 - dt.timedelta(days=back)).isoformat(), ln, eff, frame))
                if c: pn += c[0]; pok += c[1]
            p, pp = (ok / n if n else None), (pok / pn if pn else None)
            delta = lo = hi = None; flag = False
            if p is not None and pp is not None:
                delta = 100.0 * (p - pp)
                se = (p * (1 - p) / n + pp * (1 - pp) / pn) ** 0.5
                lo, hi = 100.0 * (p - pp - z * se), 100.0 * (p - pp + z * se)
                flag = delta <= -5.0 and hi < 0.0
            out.append(dict(day=day, lane=ln, effort=eff, frame=frame, n=n, success=ok,
                            success_pct=round(100.0 * p, 1) if p is not None else None,
                            landed=landed, landed_pct=round(100.0 * landed / n, 1) if n else None,
                            prior_n=pn, prior_success_pct=round(100.0 * pp, 1) if pp is not None else None,
                            delta_pt=round(delta, 1) if delta is not None else None,
                            ci95_lo_pt=round(lo, 1) if lo is not None else None,
                            ci95_hi_pt=round(hi, 1) if hi is not None else None, flag=flag))
    return out

_BLAMES = ("provider", "swarm", "brief", "host", "lane")

def _window_ctx(now, hours, lanes, since):
    now = now or dt.datetime.now(dt.timezone.utc)
    return since or iso(now - dt.timedelta(hours=hours)), _cfg_lanes() if lanes is None else lanes

def failure_rows(con, now=None, hours=168, lanes=None, since=None):
    """Failures by provider x model x cause: count, share, first/last, example, blame split (failures table, else jobs fallback)."""
    cut, lanes = _window_ctx(now, hours, lanes, since); key_by_job = _job_keys(con, lanes)
    provider_base, synthetic = collections.Counter(), []
    try: jrows = con.execute("SELECT job, lane, provider_key, coalesce(model_key, model), ended, ok, success, fail_cause, brief_type FROM jobs WHERE ended>=?", (cut,)).fetchall()
    except sqlite3.Error: jrows = []
    for job, lane, prov, model, ended, ok, success, fc, bt in jrows:
        p, m = key_by_job.get(job) or (prov or provider_of(lane, lanes.get(lane), raw_model=model), model_of(model, lane, lanes.get(lane)))
        if fc == "restart": continue
        provider_base[p] += 1
        if not _eff_ok(success, ok, bt, fc):
            if ok == 1 and fc in (None, "", "noop") and noop_expected(job): continue   # a resolver or maintenance job with nothing to change
            nochange = _nochange(ok, success, bt, fc); cause = fc or ("noop" if nochange else "other")
            synthetic.append((job, lane, p, m, ended, cause, "lane" if (nochange or cause == "noop") else "swarm"))
    fail_rows, seen = [], set()
    try: frows = con.execute("SELECT job, lane, model, ts, cause, blame FROM failures WHERE ts>=?", (cut,)).fetchall()
    except sqlite3.Error: frows = []
    for job, lane, model, ts, cause, blame in frows:
        if blame == "restart": continue
        p, m = key_by_job.get(job) or (provider_of(lane, lanes.get(lane), raw_model=model), model_of(model, lane, lanes.get(lane)))
        fail_rows.append((p, m, cause or "other", blame or "other", ts, job)); seen.add((job, lane))
    fail_rows += [(p, m, cause, blame, ts, job) for job, lane, p, m, ts, cause, blame in synthetic if (job, lane) not in seen]
    grouped = {}
    for p, m, cause, blame, ts, job in fail_rows:
        g = grouped.setdefault((p, m, cause), dict(count=0, first=None, last=None, example=None, blames=collections.Counter()))
        g["count"] += 1; g["blames"][blame] += 1
        if ts and (g["first"] is None or ts < g["first"]): g["first"] = ts
        if ts and (g["last"] is None or ts >= g["last"]): g["last"] = ts; g["example"] = job
    out = []
    for (p, m, cause), g in grouped.items():
        base = provider_base.get(p, 0); b = g["blames"]
        out.append(dict(provider=p, model=m, cause=cause, count=g["count"], share_pct=(100.0 * g["count"] / base) if base else None,
                        first_seen=g["first"], last_seen=g["last"], example_job=g["example"], blame=(b.most_common(1)[0][0] if b else "other"),
                        **{f"blame_{k}": b.get(k, 0) for k in _BLAMES},
                        blame_other=sum(v for k, v in b.items() if k not in _BLAMES)))
    return sorted(out, key=lambda r: (-r["count"], r["provider"], r["model"], r["cause"]))

def model_provider_rows(con, now=None, hours=168, lanes=None, since=None):
    """Per model x provider: jobs, success%, avg/p90 run minutes, median tok/s, cost per success, lineage and comparison mark."""
    cut, lanes = _window_ctx(now, hours, lanes, since); groups = {}
    try: rows = con.execute("SELECT job, lane, provider_key, coalesce(model_key, model), dur_s, ok, success, fail_cause, brief_type, tps, cost_usd FROM jobs WHERE ended>=?", (cut,)).fetchall()
    except sqlite3.Error: rows = []
    for job, lane, prov, model, dur, ok, success, fc, bt, tps, cost in rows:
        p = prov or provider_of(lane, lanes.get(lane), raw_model=model); m = model_of(model, lane, lanes.get(lane))
        g = groups.setdefault((m, p), dict(jobs=0, real=0, succ=0, durs=[], tps=[], cost=0.0)); g["jobs"] += 1
        if fc == "restart": continue
        g["real"] += 1; g["cost"] += cost or 0.0
        if _eff_ok(success, ok, bt, fc):
            g["succ"] += 1
            if dur is not None: g["durs"].append(dur / 60.0)
            if tps is not None: g["tps"].append(tps)
    by_model = collections.Counter(m for m, _p in groups)
    return [dict(model=m, provider=p, lineage=lineage_of(m), jobs=g["jobs"], success=g["succ"], success_pct=100.0 * g["succ"] / g["real"] if g["real"] else None,
                 avg_run_min=(sum(g["durs"]) / len(g["durs"])) if g["durs"] else None, p90_run_min=_p90(g["durs"]),
                 med_tps=statistics.median(g["tps"]) if g["tps"] else None, cost=g["cost"], cost_per_success=(g["cost"] / g["succ"]) if g["succ"] else None,
                 comparison="apples-to-apples" if by_model[m] > 1 else "different model", providers_for_model=by_model[m]) for (m, p), g in sorted(groups.items())]
