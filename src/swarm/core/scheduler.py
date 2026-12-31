"""Sweep line, insights and batching for ops_loop; env is ops_loop's live view."""
from swarm.core import config as _config, derived as _derived, settings, tools
from swarm.core import paths as _paths, telemetry as _telemetry
import datetime, os, re, time
SWEEP_INTERVAL_S = 15 * 60
SWEEP_WORK_CACHE_S = 3600
INSIGHTS = "INSIGHTS.tsv"
QUEUE_LOW_N, QUEUE_LOW_S = settings.QUEUE_LOW_N, 600   # under 10 queued briefs for 10 min wakes the ops.queue_low_wake sessions once; re-armed when the queue is back at 10


def _num(v, cast=float):
    try: return cast(v)
    except (TypeError, ValueError): return None


def sweep_queue_counts(*, env):
    out = dict.fromkeys(("total", "any", "rb", "rv", "res"), 0)
    for p in (env.ROOT / "queue").glob("*.md"):
        s = p.stem
        key = "rb" if s.startswith(("rb-", "rbb-")) else "rv" if s.startswith(("rv-", "rv2-")) else "res" if s.startswith(("res-", "resb-")) else "any"
        out["total"] += 1; out[key] += 1
    return out

def sweep_restart(*, env):
    rc, up = env.run("systemctl", "--user", "show", settings.get("ops.service_unit"), "-p", "ActiveEnterTimestamp", "--value")
    if rc or not up or up == "n/a": return "-"
    rc, stamp = env.run("date", "-u", "-d", up, "+%Y-%m-%dT%H:%MZ")
    return stamp if rc == 0 and stamp else "-"

def sweep_offload_count(now, *, env):
    return sum(1 for r in env.sr.status_rows(env.ROOT, max(0.001, (now % 86400) / 3600), at=now) if len(r) > 3 and r[3] in ("offloaded to agent37", "offloaded to ssh"))

def sweep_merges_per_hour(now, *, env):
    cutoff = now - 3600
    return sum(len(re.findall(r": merged\s+[0-9a-f]{6,40}\b", line)) for line in env.read(env.ROOT / "OPS_LOOP.log").splitlines()[-400:]
               if len(c := line.split("\t")) >= 3 and c[1] == "train" and (ep := env.sr.ts_epoch(c[0])) is not None and cutoff <= ep <= now + 60)

def sweep_paid(*, env):
    """(present, report text, lanes) for PAID_STOP.json, whether or not its day is current."""
    f = env.ROOT / "PAID_STOP.json"
    if not f.exists(): return False, "no PAID_STOP", []
    d = env.jload(f, {}); d = d if isinstance(d, dict) else {}
    lanes = [str(x) for x in d.get("lanes", [])] if isinstance(d.get("lanes", []), list) else []
    total = _num(d.get("total"))
    if total is None: return True, "PAID_STOP present", lanes
    raw = d.get("limit")
    limits = [x for v in (raw.values() if isinstance(raw, dict) else [raw]) if (x := _num(v)) is not None]
    limit = sum(limits) if limits and isinstance(raw, dict) else (limits[0] if limits else None)
    return True, f"PAID_STOP ${total:.2f}" + (f"/${limit:g}" if limit is not None else ""), lanes

def sweep_work_bytes(st, now, *, env):
    rec = st.setdefault("sweep_work", {})
    if "bytes" not in rec or now - float(rec.get("at", 0)) >= env.SWEEP_WORK_CACHE_S:
        rec["bytes"] = env.du(env.ROOT / "work") if (env.ROOT / "work").is_dir() else 0; rec["at"] = now
    return int(rec.get("bytes") or 0)

def sweep_work_fmt(n, *, env):
    if n >= env.GIB: return f"{n / env.GIB:.0f}G"
    return f"{n / 1024 ** 2:.0f}M" if n >= 1024 ** 2 else f"{n // 1024}K"

def sweep_queue_briefs(*, env):
    out = []
    try: cfg = env.sw.load()
    except (Exception, SystemExit): cfg = None
    for p in (env.ROOT / "queue").glob("*.md"):
        try: lines = p.read_text(errors="replace").splitlines()
        except OSError: continue
        if len(lines) < 2 or not lines[0].startswith("cwd:") or not lines[1].startswith("lane:"): continue
        text = "\n".join(lines)
        priv = bool(env.routing.privacy_scan(text, cfg)) or "privacy: private" in text[:400] or _derived.inherited_private(env.ROOT, p.stem, text, cfg)
        out.append({"id": p.stem, "cwd": lines[0].split(":", 1)[1].strip(), "want": lines[1].split(":", 1)[1].strip() or "any",
                    "rv": p.name.startswith("rv"), "type": _telemetry.brief_type(p.stem, text), "priv": priv})
    return out

def sweep_public(cwd, cfg, cache, *, env):
    if cwd in cache: return cache[cwd]
    common = env.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = os.path.realpath(common.removesuffix("/.git")) if common else ""
    repos = cfg.get("repos") or {}; W = os.path.expanduser(repos.get("workspace") or "")
    allowed = {os.path.realpath(r if os.path.isabs(r) else os.path.join(W, r)) for r in list(repos.get("public") or []) + list(repos.get("safe") or [])}
    private = {os.path.realpath(p) for p in env.routing.private_repo_paths(cfg)}   # a repo listed private is never public
    cache[cwd] = bool(repo and repo in allowed and not any(repo == p or repo.startswith(p + "/") for p in private))
    return cache[cwd]

def sweep_lane_match(lane, L, brief, cfg, is_public, *, env):
    want, rv = brief["want"], brief["rv"]
    lanes, tool = cfg.get("lanes", {}), tools.of(L); keeps = settings.lane(lanes.get(want) or {}, "keep_pins"); only = settings.lane(L, "only")
    if want != lane and (keeps == "wait" or L.get("pinned_only")): return False
    if only in ("rv", "build") and rv != (only == "rv"): return False
    if only and only not in ("rv", "build") and want != lane and brief.get("type", "review" if rv else "") not in settings.only_types(only): return False
    if not tool.checkout: mine = want == lane if tool.builds else rv
    elif settings.lane(L, "reserve"): mine = want == lane
    else:
        same_pool = want in lanes and L.get("pool") and lanes[want].get("pool") == L.get("pool")
        mine = want == lane or bool(same_pool) or want in settings.lane(L, "also_takes") or (want == "any" and settings.lane(L, "any")) or (tool.any_review and (rv or keeps != "always"))
    return bool(mine and (rv or tool.builds) and (L.get("privacy") == "any" or (is_public(brief["cwd"]) and not brief.get("priv"))))

def sweep_idle_lane(cfg, run_counts, paid_lanes, now, load, *, env):
    if (env.ROOT / "STOP").exists() or (env.ROOT / "DRAIN").exists(): return ""
    if load >= settings.load_stop(cfg): return ""
    if not (briefs := env.sweep_queue_briefs()): return ""
    holds, pubcache = env.jload(env.ROOT / "pauses.json", {}).get("holds", {}), {}
    def is_public(cwd): return env.sweep_public(cwd, cfg, pubcache)
    for lane, L in (cfg.get("lanes") or {}).items():
        cap = _num(L.get("cap"), int) or 0
        if cap <= run_counts.get(lane, 0) or lane in paid_lanes: continue
        try: used = float(env.routing.lane_quota(cfg, lane, env.ROOT, now).get("used") or 0)
        except Exception: used = 0
        if used >= 0.98: continue
        live = env.ROOT / "live" / lane
        try: live_ok = live.exists() and now - live.stat().st_mtime < 2400
        except OSError: live_ok = False
        if env.routing.lane_held(holds, lane, L, now) and not live_ok: continue
        if any(env.sweep_lane_match(lane, L, b, cfg, is_public) for b in briefs): return lane
    return ""

def sweep_finished_unmerged(*, env):
    states = env.land_ready._job_states(env.ROOT)
    active = {p.stem for d in ("queue", "taken") for p in (env.ROOT / d).glob("*.md")}
    chain = lambda s: _paths.CHAIN.sub("", s)
    count, seen = 0, set()
    for line in env.read(env.land_ready_file(env.ROOT)).splitlines():
        f = line.split("\t")
        if len(f) < 6 or f[1] in seen or not f[2].isdigit() or int(f[2]) <= 0: continue
        seen.add(f[1])
        tid = f[1].removeprefix("lane/").removesuffix("-swarm")
        state = states.get(tid)
        if state != "ok" and not (state is None and f[5] == "READY"): continue
        base = chain(tid)
        if any(not s.startswith(("rv-", "rv2-", "rb-", "rbb-", "res-", "resb-")) and chain(s) == base for s in active): continue
        count += 1
    return count

def sweep_flag(st, text, *, env):
    if text not in st.setdefault("exceptions", []): env.flag(st, text)

def north_star(now, *, env):
    try:
        day = env.north_star_day(now) if hasattr(env, "north_star_day") else None
        return env.north_star_line(now, day) if day else env.north_star_line(now)
    except Exception as e:
        day = datetime.datetime.fromtimestamp(now - 86400, datetime.timezone.utc).strftime("%Y-%m-%d")
        return f"north {day} no reading ({type(e).__name__})"

def sweep_line(st, now=None, *, env):
    """Append the read-only sweep line to OVERNIGHT.md and raise persistent flags."""
    now = time.time() if now is None else now
    rec = st.setdefault("sweep", {})
    if now - float(rec.get("at", 0)) < env.SWEEP_INTERVAL_S: return ""
    cfg, q = env.sw.load(), env.sweep_queue_counts()
    try: load = os.getloadavg()[0]
    except OSError: load = 0.0
    dtnow = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    run_counts = env.pulse.running_counts(env.ROOT, dtnow)
    paid_present, paid_text, paid_lanes = env.sweep_paid()
    work_b, merges_h, ready = env.sweep_work_bytes(st, now), env.sweep_merges_per_hour(now), env.pulse.ready_count(env.ROOT)
    unmerged, offload = env.sweep_finished_unmerged(), env.sweep_offload_count(now)
    line = (f"{dtnow.strftime('%Y-%m-%dT%H:%MZ')} sweep: queue {q['total']} (any {q['any']}, rb {q['rb']}, rv {q['rv']}, res {q['res']}), "
            f"load {load:.1f}, restart {env.sweep_restart()}, offload {offload}, {paid_text}, work/ {env.sweep_work_fmt(work_b)} cached, "
            f"merges/h {merges_h}, READY {ready}, unmerged finished {unmerged}, {env.north_star(now)}")
    if rec.get("queue_depth") != q["total"]: rec["queue_depth"], rec["queue_since"] = q["total"], now
    stalled = now - float(rec.get("queue_since", now)) >= 1800
    idle = env.sweep_idle_lane(cfg, run_counts, paid_lanes, now, load) if stalled else ""
    if stalled and idle: env.sweep_flag(st, "sweep: queue depth unchanged 30 min with an idle lane that could take a brief")
    if paid_present: env.sweep_flag(st, "sweep: PAID_STOP.json is present")
    if work_b > (cap := settings.get("tidy.work_max_gb", cfg)) * 1024 ** 3: env.sweep_flag(st, f"sweep: work/ is over {cap:g} GB")
    if 0 < (most := settings.get("ops.ready_max", cfg)) < ready: env.sweep_flag(st, f"sweep: READY is over {most}")
    rises = env.archive.backlog_rises(env.archive.backlog_daily(env.ROOT, now=now, R=cfg, write=not env.DRY))
    if rises: env.sweep_flag(st, "sweep: unmerged up %d to %d in %s" % (rises[0][3], rises[0][1], rises[0][0]))
    if not env.DRY:
        with open(env.ROOT / "OVERNIGHT.md", "a") as fh: fh.write(line + "\n")
    rec["at"] = now
    return f"appended OVERNIGHT sweep: queue {q['total']}, READY {ready}"

def queue_low_wake(st, now=None, *, env):
    """One wake each to the sessions of ops.queue_low_wake once the queue has stayed under QUEUE_LOW_N for QUEUE_LOW_S; re-armed at QUEUE_LOW_N."""
    now = time.time() if now is None else now
    if not (sessions := settings.get("ops.queue_low_wake")): return ""
    n = sweep_queue_counts(env=env)["total"]
    if n >= QUEUE_LOW_N:
        st.pop("queue_low_since", None); st.pop("queue_low_woke", None)
        return ""
    since, woke = st.setdefault("queue_low_since", now), st.setdefault("queue_low_woke", [])
    if now - since < QUEUE_LOW_S or env.DRY: return ""
    msg = f"swarm: the queue has {n} briefs, under {QUEUE_LOW_N} for {int((now - since) // 60)} min; refill it or check why it is not filling"
    sent = [s for s in sessions if s not in woke and env.wake(s, msg)]
    woke += sent
    return f"woke {', '.join(sent)}: queue {n} under {QUEUE_LOW_N}" if sent else ""


def insight_since(now, hours=24, *, env=None):
    return datetime.datetime.fromtimestamp(now - hours * 3600, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")

def insight(st, step, subject, value, threshold, text, now, *, env):
    """Append one finding to the INSIGHTS file; no Telegram."""
    ts = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    if not env.DRY:
        with open(env.ROOT / env.INSIGHTS, "a") as fh:
            if fh.tell() == 0: fh.write("ts\tstep\tsubject\tvalue\tthreshold\n")
            fh.write(f"{ts}\t{step}\t{subject}\t{value}\t{threshold}\n")
    return f"{step}:{subject}"

def rv_findings(con, since, *, env):
    rows = con.execute("SELECT r.model, p.model, p.landed, r.tokens_in FROM jobs r LEFT JOIN jobs p ON p.job=substr(r.job,4) WHERE r.kind='rv' AND r.ended>=?", (since,)).fetchall()
    total, waste = sum(r[3] or 0 for r in rows), sum(r[3] or 0 for r in rows if r[2] == 0)
    pct = 100.0 * waste / total if total else 0
    out = [("rv_waste", "rv", f"{waste} in ({pct:.0f}%)", "3M or 20%", f"rv waste: {waste} input tokens ({pct:.0f}% of rv) on never-landed parents; stop rv for no-commit parents")] if waste > 3_000_000 or pct > 20 else []
    return out

def lane_findings(con, since, *, env=None):
    return [("lane_yield", lane, f"ok {ok}/{n} landed {landed}", "60% ok or 10% landed", f"lane {lane}: {ok}/{n} ok, {landed} landed in 24 h")
            for lane, n, ok, landed in con.execute("SELECT lane, count(*), coalesce(sum(ok),0), coalesce(sum(landed),0) FROM jobs WHERE ended>=? GROUP BY lane HAVING count(*)>=10", (since,))
            if ok * 100 < 60 * n or landed * 10 < n]

def wait_findings(con, since, *, env=None):
    return [("wait_p95", repo, f"{n} over 1800s, max {mx:.0f}s", "3 or 7200s", f"repo {repo}: {n} waits over 30 min, max {mx:.0f}s")
            for repo, n, mx in con.execute("SELECT repo, sum(wait_s>1800), max(wait_s) FROM jobs WHERE ended>=? AND wait_s IS NOT NULL AND repo<>'' GROUP BY repo", (since,))
            if (n or 0) >= 3 or (mx or 0) > 7200]

def frame_ab(st, con, since, *, env):
    """The frames ab winner per lane and job kind: same-kind arms only, two distinct arms, and nothing when the arms are identical or the samples are not comparable.
    Landed reads before ok, so a landed loss never crowns a frame arm; landed ties fall to ok.
    When off beats every arm the status session hears the frames-lose outcome (turn frames off) instead of silence."""
    try:
        rows = con.execute("SELECT j.lane, coalesce(j.kind,'') kind, coalesce(nullif(s.frame,''),'off') arm, count(*) n, sum(j.ok) ok, sum(j.landed) landed, "
                           f"sum(CASE WHEN {_telemetry.restart_sql('j')} THEN 1 ELSE 0 END) rst, sum(coalesce(j.tokens_in,0)+coalesce(j.tokens_out,0)) tok, median(j.dur_s) med_s "
                           "FROM job_settings s JOIN jobs j ON j.id=s.id WHERE j.ended>=? GROUP BY 1, 2, 3", (since,)).fetchall()
    except Exception: return ""
    groups = {}
    for lane, kind, arm, n, ok, landed, rst, tok, med in rows:
        groups.setdefault((lane, kind), {})[arm] = (n, ok, landed, rst, tok or 0, med)
    def pct_ok(v):
        n, ok, landed, rst, tok, med = v
        return 100.0 * ok / max(1, n - rst)
    def pct_landed(v):
        n, ok, landed, rst, tok, med = v
        return 100.0 * landed / n
    def score(v):
        n, ok, landed, rst, tok, med = v
        return (pct_landed(v), pct_ok(v), -(tok or 0) / max(1, n), -(med or 0))
    out = []; loses = []
    for (lane, kind), arms in sorted(groups.items()):
        off = arms.get("off")
        if not off or off[0] < 30: continue
        cands = [(arm, v) for arm, v in arms.items() if arm != "off" and v[0] >= 30]
        if not cands: continue
        offc = score(off)
        best = max(((arm, score(v), v) for arm, v in cands), key=lambda x: x[1])
        if best[1] < offc:
            loses.append((lane, kind, best[0], best[2], off))
            continue
        if best[1] == offc: continue
        win, wv = best[0], best[2]
        out.append((lane, kind, win, wv, off))
    sent = st.setdefault("frame_ab", {}); now = time.time()
    def post(text, key, to):
        old = sent.get(key, sent.get(key.rsplit("/", 1)[0]))
        if now - (old or 0) < 12 * 3600: return False
        if env.post(st, to, text): sent[key] = now; return True
        return False
    for lane, kind, win, wv, off in out:
        text = (f"frames ab {lane} {kind}: {win} beats off (ok {pct_ok(wv):.0f}% vs {pct_ok(off):.0f}%, "
                f"landed {pct_landed(wv):.0f}% vs {pct_landed(off):.0f}%, {wv[0]} vs {off[0]} jobs 24h); keep frames on")
        post(text, f"{lane}/{kind}", _config.site("audit"))
    for lane, kind, arm, v, off in loses:
        text = (f"frames ab {lane} {kind}: off beats {arm} (ok {pct_ok(off):.0f}% vs {pct_ok(v):.0f}%, "
                f"landed {pct_landed(off):.0f}% vs {pct_landed(v):.0f}%, {off[0]} vs {v[0]} jobs 24h); frames lose here, turn frames off for this lane")
        post(text, f"{lane}/{kind}", _config.status_recipient())
    wins = [f"{l}/{k}:{w}" for l, k, w, *_ in out] + [f"{l}/{k}:off" for l, k, *_ in loses]
    return "; ".join(wins)

def noop_finding(*, env):
    ok = [r for r in list(env.sw.status_rows(24))[-500:] if len(r) > 4 and not env.routing.noop_expected(r[2])
          and ((r[3] == "ok" and (r[4] == "no-change" or r[4].startswith("commits="))) or r[3] in ("noop", "no_work"))]
    n = len(ok); noop = sum(r[3] in ("noop", "no_work") or r[4] == "no-change" or r[4] == "commits=0" for r in ok)
    if n and noop * 4 > n:
        return [("noop_ok", "ok", f"{noop}/{n} ({100 * noop / n:.0f}%)", "25%", f"{noop}/{n} ok rows changed nothing; check that briefs ask for a needed change")]
    return []

def noop_lane_findings(con, since, *, env):
    rows = con.execute(f"SELECT lane, count(*), sum({env.tele().nochange_sql()}) FROM jobs WHERE ended>=? AND brief_type='build' GROUP BY lane HAVING count(*)>=2", (since,)).fetchall()
    return [("noop_lane", lane, f"{noop}/{n} ({100 * noop / n:.0f}%)", "25%", f"lane {lane}: {noop}/{n} build jobs no-op in 24 h; give it fewer build briefs")
            for lane, n, noop in rows if noop * 4 > n]

def claude_finding(now, *, env):
    try:
        day = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")
        try:
            for line in (env.ROOT / env.INSIGHTS).read_text().splitlines()[1:]:
                c = line.split("\t")
                if len(c) >= 3 and c[1].startswith("claude") and c[2] == day: return []
        except OSError: pass
        kw = {} if env.ROOT == env.paths.ROOT else {"projects": env.ROOT / ".claude" / "projects"}
        rows = [r for r in env.tele().claude_usage(days=1, now=now, **kw) if r["day"] == day]
        if not rows: return []
        cost = sum(r["cost_usd"] for r in rows); tok = sum(r["tokens_in"] + r["tokens_out"] for r in rows)
        cr = sum(r["cache_read"] for r in rows); cw = sum(r["cache_write"] for r in rows); msgs = sum(r["messages"] for r in rows)
        return [("claude", day, f"claude_line ${cost:.2f} est, {tok} tok, cache {cr} read/{cw} write", "daily",
                 f"claude {day}: ${cost:.2f} est, {tok} tok ({msgs} msgs), cache {cr} read / {cw} write, {len(rows)} model(s); {msgs} msgs, {len(rows)} model(s)")]
    except Exception: return []

def lane_table_rows(st, now, *, env):
    """INSIGHTS per-lane table rows (24h and 1h)."""
    try:
        tm = env.tele()
        if not env.telemetry_file(env.ROOT).exists(): return ""
        con = tm.connect(ro=True)
        try:
            nowdt = datetime.datetime.fromtimestamp(now, datetime.timezone.utc) if isinstance(now, (int, float)) else now
            try: cfg = env.routing.load()
            except BaseException: cfg = {"lanes": {}}
            pulse, n = env.pulse, 0
            for hours in (24, 1):
                for lane, r in sorted(tm.lane_rows(con, nowdt, hours).items()):
                    m = pulse.lane_quota_rec(env.ROOT, cfg, lane, nowdt) or {}; u = m.get("used_pct"); t = tm.lane_target(cfg, lane)
                    val = (f"{hours}h jobs {r['jobs']} ok {r['ok_n']} FAIL {r['failed_n']} fail% {'-' if r['fail_pct'] is None else round(r['fail_pct'])}"
                           f" causes {r['causes']} stopped_rq {r['stopped_rq']} Mtok {r['tok_all']/1e6:.2f} MtokF {r['tok_failed']/1e6:.2f}"
                           f" ktok/ok {'-' if r['ktok_ok'] is None else round(r['ktok_ok'],1)} ktok/land {'-' if r['ktok_land'] is None else round(r['ktok_land'],1)}"
                           f" q% {'-' if u is None else round(u)} tgt% {'-' if t is None else round(t*100)}")
                    env.insight(st, "lane_table", f"{lane} {hours}h", val, "-", "-", now); n += 1
            return f"lane_table rows {n}"
        finally: con.close()
    except Exception: return ""

def insights(st, now=None, *, env):
    """Read-only: findings in INSIGHTS.tsv, no routing or queue changes."""
    now = time.time() if now is None else now
    found = []
    if env.telemetry_file(env.ROOT).exists():
        con = env.tele().connect(ro=True)
        try:
            since = env.insight_since(now)
            found = env.rv_findings(con, since) + env.lane_findings(con, since) + env.wait_findings(con, since) + env.noop_lane_findings(con, since)
            env.frame_ab(st, con, since)
        finally: con.close()
    found = found + env.claude_finding(now) + (env.noop_finding() if env.status_file(env.ROOT).exists() else [])
    keys = [env.insight(st, *f, now=now) for f in found]; st["insight_prev"] = keys; lt = env.lane_table_rows(st, now)
    return (f"{len(found)} findings: {', '.join(keys)}" if found else "") + (f"; {lt}" if lt else "")
