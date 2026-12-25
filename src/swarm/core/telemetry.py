"""The event store: telemetry.db (SQLite, WAL, git-ignored) is the source of truth for lane scorecards.
Tables: jobs, meter, tune, job_settings, lane_hist, lands; views lane_day, settings_summary, v_provider/v_speed/v_cost/v_plan_use/v_failures/v_coverage.
Schema changes go through MIGRATIONS (PRAGMA user_version, backup telemetry.db.v<N>.bak); `swarm telemetry backfill` fills old rows NULL-only.
ingest() is idempotent and reads the status ledger, opencode.db (tokens and speed), POOL_USAGE.tsv, POOL_TUNE.tsv and run.py's out/<job>.<lane>.json records.
`swarm sql` opens read-only; scorecard.py exports to LANES.tsv, SPEED_SETTINGS.tsv and SETTINGS.tsv."""
import collections, datetime as dt, json, pathlib, re, sqlite3, statistics, sys, time, urllib.request

from swarm.core import brief as _brief
from swarm.core import config as routing
from swarm.core import history as sr
from swarm.core import quota as _quota
from swarm.core.landing import proof as lp
from swarm.core.landing import restack as rebase
from swarm.core.paths import ROOT
from swarm.core import telemetry_parse as _tp
from swarm.core import telemetry_views as _tv
from swarm.core import telemetry_schema as _tschema
from swarm.core import telemetry_boxes as _boxes
from swarm.core import telemetry_export as _export
from swarm.core import telemetry_ingest as _ingest
from swarm.core import task as _task
from swarm.core.flat import forward as _forward
from swarm.core.telemetry_views import (PROVIDER_KEYS, LANE_DEFAULTS, LINEAGE_RULES, RESULTS, WAIT_CAUSES, TOKEN_CLASSES, REQUIRED,
    success_sql, _default, _lane_cfg, _gw, provider_of, model_key, lineage_of, model_of, _eff_ok, _job_keys, _p90, _class_of, class_sql,
    coverage_alarms, results_split, lane_rows, lane_times_outcome, failure_rows, model_provider_rows)

OCDB = pathlib.Path.home() / ".local/share/opencode/opencode.db"
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
THINK_DEFAULT = "provider default"

def plan_name(provider, billing, usd, period):
    if billing == "plan" and usd: return f"{provider} ${float(usd):g}/{period or 'month'}"
    return billing if billing in ("payg", "free", "promo") else "unknown"

def lane_meta(lane, L):
    L = _lane_cfg(lane, L) or {}
    pk, billing, usd = provider_of(lane, L, raw_model=L.get("model")), L.get("billing"), L.get("plan_usd")
    return dict(provider_key=pk, route=_gw(lane, L), billing=billing, model=L.get("model"), plan_usd=float(usd) if usd else None,
                plan_period=L.get("plan_period"), tool=L.get("tool"), active=int(bool(L.get("cap"))))

def _cfg_lanes():
    try: lanes = json.loads(routing.PATH.read_text()).get("lanes", {})
    except (OSError, ValueError, SystemExit): return {}
    for lane, L in lanes.items():
        if isinstance(L, dict) and L.get("gateway") is True: L["gateway"] = f"gw-{lane}"
    return lanes

HIST = ("provider_key", "route", "billing", "model", "plan_usd", "plan_period", "tool", "active")

def sync_lanes(con, lanes, now=None):
    """lane_hist gets a row when a lane's routing entry differs from its latest one; lanes known only from jobs are 'historical'."""
    ts = _ts(now or dt.datetime.now(dt.timezone.utc))
    q = f"INSERT OR IGNORE INTO lane_hist (lane, ts, {', '.join(HIST)}, source) VALUES ({','.join('?' * (len(HIST) + 3))})"
    for lane, L in lanes.items():
        m = tuple(lane_meta(lane, L)[k] for k in HIST)
        if con.execute(f"SELECT {', '.join(HIST)} FROM lane_hist WHERE lane=? ORDER BY ts DESC LIMIT 1", (lane,)).fetchone() != m:
            con.execute(q, (lane, ts, *m, "routing" + ".json"))
    for lane, first in con.execute("SELECT lane, min(ended) FROM jobs WHERE lane IS NOT NULL AND lane NOT IN (SELECT lane FROM lane_hist) GROUP BY lane").fetchall():
        con.execute(q, (lane, first or ts, provider_of(lane), None, None, None, None, None, None, 0, "historical"))

def lane_at(con, lane, ts):
    """The lane_hist entry in force at ts (the earliest one for older rows), else {}."""
    r = (con.execute(f"SELECT {', '.join(HIST)} FROM lane_hist WHERE lane=? AND ts<=? ORDER BY ts DESC LIMIT 1", (lane, ts or "")).fetchone()
         or con.execute(f"SELECT {', '.join(HIST)} FROM lane_hist WHERE lane=? ORDER BY ts LIMIT 1", (lane,)).fetchone())
    return dict(zip(HIST, r)) if r else {}

def _sync_landed(con):
    """jobs.landed=1 exactly on lands.job_row_id."""
    want = "(id IN (SELECT job_row_id FROM lands WHERE job_row_id IS NOT NULL))"
    con.execute(f"UPDATE jobs SET landed={want} WHERE coalesce(landed,0) != {want}")

def _land_tasks(con):
    """A proven landing by any route (train, hand or PR merge) closes its task, but not one reopened after the proof."""
    con.executemany("""UPDATE task SET state='landed', step='merged', landed_sha=coalesce(?, landed_sha), changed=?
        WHERE id=? AND (state='archived' OR (state='closed' AND step='ended') OR (state='open' AND step='built' AND changed<=?))""",
        [(sha, ts, _task.canonical(brief), ts) for brief, sha, ts in con.execute("SELECT brief_id, merge_sha, ts FROM lands WHERE basis='proof'").fetchall()])

def credit_lands(con, root=None, now=None, briefs=None, cwds=None):
    """One lands row per brief lineage on positive landed_proof for a lane/<job>-swarm branch; without briefs, recent unlanded lineages."""
    root = pathlib.Path(root or ROOT); now = now or dt.datetime.now(dt.timezone.utc); cwds = cwds or {}
    q = "SELECT DISTINCT brief_id FROM jobs WHERE brief_id IS NOT NULL AND brief_id NOT IN (SELECT brief_id FROM lands)"
    todo = [r[0] for r in con.execute(q + ("" if briefs is not None else " AND ended>=?"), () if briefs is not None else (iso(now - dt.timedelta(days=7)),))]
    if briefs is not None: todo = [b for b in todo if b in set(briefs)]
    new, seen, repos, dirs = [], {}, {}, {}
    def repo_of(cwd):
        """(default branch, lane branches inside it, every lane's tip), read once per repo however many worktrees name it."""
        if cwd not in dirs: dirs[cwd] = lp.repo_key(cwd) if pathlib.Path(cwd).is_dir() else ""
        if (key := dirs[cwd]) and key not in repos:
            try:
                main = rebase.default_branch(cwd)
                repos[key] = (main, set((rebase.git(cwd, "for-each-ref", f"--merged={main}", "--format=%(refname:short)", "refs/heads/lane/") or "").split()), lp.lane_tips(cwd))
            except Exception: repos[key] = (None, set(), {})
        return repos.get(key, (None, set(), {}))
    for brief in todo:
        rows = con.execute(f"SELECT id, job, {success_sql()}, head_sha, base_sha FROM jobs WHERE brief_id=? ORDER BY ended DESC, rowid DESC", (brief,)).fetchall()
        proven = []
        for job in dict.fromkeys(r[1] for r in rows):
            cwd = cwds.get(job) or _brief_cwd(job)
            if not cwd: continue
            cwd, br = str(pathlib.Path(cwd).expanduser()), f"lane/{job}-swarm"
            main, merged, tips = repo_of(cwd)
            if br not in merged:   # archived, or landed rebased: the ledger or train row must hold this repo's current tip
                tip = tips.get(br, ("", ""))[1]
                if not (tip and lp.landing(root, cwd, br, tip, main)[0]): continue
            if (cwd, br) not in seen:
                try:
                    seen[cwd, br] = main if lp.landed_proof(cwd, br, main, status_file=sr.status_file(root))[0] else None
                except Exception: seen[cwd, br] = None
            if seen[cwd, br]: proven.append((job, cwd, br, seen[cwd, br]))
        if not proven: continue
        job, cwd, br, main = proven[0]
        wins = [r for r in rows if r[2] == 1]
        row = next((r[0] for r in wins if r[3] and r[3] != r[4] and rebase._g(cwd, "merge-base", "--is-ancestor", r[3], main)[0] == 0), None)
        if row is None:
            on = [r[0] for r in wins if r[1] in {p[0] for p in proven}]
            row = on[0] if len(on) == 1 else None
        ref = lp.lane_ref(cwd, br) or f"refs/heads/{br}"
        tip = rebase.git(cwd, "rev-parse", "--verify", "-q", ref) or ""
        merge = (rebase.git(cwd, "rev-list", "--merges", "--ancestry-path", "--reverse", f"{ref}..{main}") or "").split("\n")[0]
        if rebase._g(cwd, "merge-base", "--is-ancestor", ref, main)[0]: merge = lp.landing(root, cwd, br, tip, main)[0]   # rebased: the train's merge
        repo = rebase.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir") or None
        new.append((brief, repo, br, merge or None, row, "proof", _ts(now)))
    # written only now, so no git call runs while the write lock is held
    added = con.executemany("INSERT OR IGNORE INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts) VALUES (?,?,?,?,?,?,?)", new).rowcount if new else 0
    _sync_landed(con); _land_tasks(con)
    return added

def _legacy_lands(con, now):
    """A landed=1 from before the lands table: credit the existing landed success row, else the sole success attempt, else no row."""
    sx, lx = success_sql(), success_sql("lands_jobs")
    pick = f"""(SELECT CASE WHEN sum(CASE WHEN {lx}=1 AND coalesce(lands_jobs.landed,0)=1 THEN 1 ELSE 0 END)=1
        THEN max(CASE WHEN {lx}=1 AND coalesce(lands_jobs.landed,0)=1 THEN id END)
        WHEN sum(CASE WHEN {lx}=1 THEN 1 ELSE 0 END)=1 THEN max(CASE WHEN {lx}=1 THEN id END) END
        FROM jobs lands_jobs WHERE lands_jobs.brief_id=lands.brief_id)"""
    con.execute(f"""UPDATE lands SET job_row_id={pick} WHERE basis='legacy' AND (job_row_id IS NULL OR job_row_id IN (SELECT id FROM jobs WHERE {success_sql()}=0))
        AND job_row_id IS NOT {pick}""")
    for (brief,) in con.execute("SELECT DISTINCT brief_id FROM jobs WHERE landed=1 AND brief_id IS NOT NULL").fetchall():
        wins = con.execute(f"SELECT id, coalesce(landed,0) FROM jobs WHERE brief_id=? AND {sx}=1", (brief,)).fetchall()
        row = next((i for i, landed in wins if landed == 1), wins[0][0] if len(wins) == 1 else None)
        con.execute("INSERT OR IGNORE INTO lands (brief_id, job_row_id, basis, ts) VALUES (?,?,'legacy',?)", (brief, row, _ts(now)))
    _sync_landed(con)

def coverage_warnings(con, win="48h"):
    """Status warnings only (never alerts): lanes with >10 new jobs and under 90% filled for model, thinking, fast or billing."""
    if con.execute("PRAGMA user_version").fetchone()[0] < len(MIGRATIONS):
        path = con.execute("PRAGMA database_list").fetchone()[2]
        if not path: return []
        w = connect(path=path)
        try: return coverage_warnings(w, win)
        finally: w.close()
    by = collections.defaultdict(list)
    for lane, col, n, nulls, pct in con.execute(
            f"SELECT lane, column_name, n, nulls, null_pct FROM v_coverage WHERE win=? AND column_name IN {GAP_COVER} "
            "AND n>10 AND null_pct>10.0 ORDER BY lane, column_name", (win,)):
        by[lane].append(f"{col} {100.0 - pct:.0f}% filled")
    return [f"telemetry coverage WARNING: {lane} under 90% filled: {', '.join(v)}" for lane, v in by.items()]


def results(window="24h", lane=None):
    """Read-only wrapper for `swarm stats`: results_split over telemetry.db for 24h | 7d | all."""
    ago = {"24h": "-24 hours", "7d": "-7 days"}.get(window, "-100 years")
    con = connect(ro=True)
    try: return results_split(con, con.execute(f"SELECT strftime('%Y-%m-%dT%H:%MZ','now','{ago}')").fetchone()[0], lane=lane)
    finally: con.close()

def connect(ro=False, path=None, timeout=30):
    p = pathlib.Path(path or ROOT / "telemetry.db")
    con = _task.connect(p, timeout=timeout, ro=ro, isolation_level="", schema=False)
    con.create_aggregate("median", 1, _Median)
    if not ro and not migrate(con, p, globals()):
        con.close(); raise sqlite3.OperationalError("telemetry.db not migrated (locked): retry next tick")
    return con

def db_path(root=None):
    """The unified telemetry db path: root (or this module's ROOT) / telemetry.db."""
    return pathlib.Path(root or ROOT) / "telemetry.db"

def open_ro(root=None, path=None):
    """Read-only connection to the unified telemetry db: never migrates, never writes (the reports' one opener)."""
    return connect(ro=True, path=path or db_path(root))

def query(sql, args=()):   # read-only: the `swarm sql` path
    con = connect(ro=True); con.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)   # ATTACH would create a file even here
    try:
        cur = con.execute(sql, args); return [d[0] for d in cur.description], cur.fetchall()
    finally: con.close()

def log_tune(lane, old, new, reason, ts=None):
    con = connect(); con.execute("INSERT OR IGNORE INTO tune (ts, lane, old, new, reason) VALUES (?,?,?,?,?)", (ts or time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()), lane, old, new, reason)); con.commit(); con.close()

def _lane_window(con, lane, now, hours, min_tps=1):
    """(real_count, success_pct, median_tps) for one lane over the last hours."""
    rows = con.execute(f"SELECT {success_sql()}, fail_cause, tps FROM jobs WHERE lane=? AND ended>=?", (lane, iso(now - dt.timedelta(hours=hours)))).fetchall()
    real = [r for r in rows if r[1] != "restart"]
    tps = [r[2] for r in rows if r[0] and (r[2] is not None if min_tps > 1 else r[2])]
    return len(real), (100.0 * sum(1 for r in real if r[0]) / len(real) if real else None), (statistics.median(tps) if len(tps) >= min_tps else None)

def degraded(con, lane, now=None):
    """DEGRADED reason (1 h success% >=20 pt under 24 h, or 1 h median tps <60% of 24 h, or 2 provider failures with no success since), else ''."""
    own, now = con is None, now or dt.datetime.now(dt.timezone.utc); con = con or connect(ro=True)
    try:
        n1, ok1, t1 = _lane_window(con, lane, now, 1, min_tps=3); _n24, ok24, t24 = _lane_window(con, lane, now, 24, min_tps=3)
        if n1 >= 5 and ok1 is not None and ok24 is not None and ok1 <= ok24 - 20: return f"1h success {ok1:.0f}% vs 24h {ok24:.0f}%"
        if t1 is not None and t24 is not None and t1 < 0.6 * t24: return f"1h tps {t1:.0f} <60% of 24h {t24:.0f}"
        rows = con.execute("SELECT cause, blame, ts FROM failures WHERE lane=? AND ts>=? ORDER BY ts DESC, job LIMIT 2", (lane, iso(now - dt.timedelta(hours=1)))).fetchall()
        prov = lambda c, b: b == "provider" and bool(re.search(r"429|5xx|5\d\d|timeout|rate_limit|unavailable|outage|gateway|server_5", c or ""))
        if len(rows) < 2 or not all(prov(c, b) for c, b, _ in rows): return ""
        return "" if con.execute(f"SELECT 1 FROM jobs WHERE lane=? AND ended>=? AND {success_sql()} LIMIT 1", (lane, rows[-1][2])).fetchone() else "2 consecutive provider failures"
    except sqlite3.Error: return ""
    finally:
        if own: con.close()

def common_causes_lines(rows, top=3):
    """Top causes per provider from failure_rows, with across-providers (fix in general) vs one-provider (fix per provider)."""
    byprov, cross = collections.defaultdict(list), collections.defaultdict(set)
    for r in rows:
        byprov[r["provider"]].append(r); cross[r["cause"]].add(r["provider"])
    lines = []
    for prov in sorted(byprov, key=lambda p: (-sum(x["count"] for x in byprov[p]), p)):
        agg = collections.Counter()
        for x in byprov[prov]: agg[x["cause"]] += x["count"]
        parts = [f"{cause} {n} ({'across providers: fix in general' if len(cross[cause]) > 1 else 'one provider: fix per provider'})"
                 for cause, n in agg.most_common(top)]
        lines.append(f"{prov}: " + "; ".join(parts))
    return lines

def common_causes_text(con=None, now=None, days=7, lanes=None):
    """Weekly common-causes digest text for ops_loop.failures_digest."""
    own = con is None
    if own: now = now or dt.datetime.now(dt.timezone.utc); con = connect(ro=True)
    try: lines = common_causes_lines(failure_rows(con, now=now, hours=days * 24, lanes=lanes))
    finally:
        if own: con.close()
    return "swarm common causes (7d): " + (" | ".join(lines) if lines else "none")

def token_parts_sql(a="jobs"):
    """(fresh input, cache read+write, output+reasoning) SQL expressions; legacy box rows keep fresh+cache in tokens_in."""
    cache = f"coalesce({a}.tok_cache_read,{a}.tok_cache_combined,0)"
    fresh = (f"CASE WHEN {a}.tok_in_fresh IS NOT NULL THEN {a}.tok_in_fresh "
             f"WHEN {a}.where_run IN ('box','agent37') AND {cache}>0 THEN max(0,coalesce({a}.tokens_in,0)-{cache}) "
             f"ELSE coalesce({a}.tokens_in,0) END")
    cache = f"({cache}+coalesce({a}.tok_cache_write,0))"
    out = f"CASE WHEN {a}.tok_output IS NOT NULL THEN {a}.tok_output+coalesce({a}.tok_reasoning,0) ELSE coalesce({a}.tokens_out,0) END"
    return fresh, cache, out

def token_total_sql(a="jobs"):
    """SQL expression for a job's total tokens incl cache reads/writes and reasoning."""
    fresh, cache, out = token_parts_sql(a)
    return f"({fresh}+{cache}+{out})"

def _ts_epoch(s):
    try: return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception: return None

def burn_block(root, cfg, lane, now=None, rec=None):
    """Binding-window burn for one lane: points/job, jobs left and run-out time at the last meter pair pace."""
    root = pathlib.Path(root); now = time.time() if now is None else (now.timestamp() if hasattr(now, "timestamp") else now)
    if not rec: return "-"
    kind, pct = rec["binding"]
    w = next((x for x in rec["windows"] if x["kind"] == kind), {})
    read_at = w.get("read_at") or now
    L = (cfg.get("lanes") or {}).get(lane, {})
    spec = _quota._parse_resets(next((x.get("resets", "rolling") for x in _quota.quota_windows(L, lane) if x.get("kind") == kind), "rolling"), kind)
    start = read_at - _quota.QWIN_S.get(kind, 18000) if spec["mode"] == "rolling" else _quota._fixed_bounds(kind, spec, read_at)[0]
    stamp = lambda t: time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
    p = root / "telemetry.db"
    def q(sql, args):
        if not p.exists(): return []
        try:
            con = connect(ro=True, path=p)
            try: return con.execute(sql, args).fetchall()
            finally: con.close()
        except sqlite3.Error: return []
    row = q("SELECT count(*) FROM jobs WHERE lane=? AND ended>=? AND ended<=? AND coalesce(fail_cause,'')<>'restart'", (lane, stamp(start), stamp(read_at)))
    n = int(row[0][0]) if row else 0
    pts = (pct / n) if n else None
    jobs_left = None if not pts else max(0, int((100.0 - pct) / pts))
    pairs = []
    for t, lab, f in q("SELECT ts, window, used_frac FROM meter WHERE lane=? ORDER BY ts", (lane,)):
        e = _ts_epoch(t) if _quota._kind_from_label(lab) == kind and f is not None else None
        if e is not None: pairs.append((e, float(f) * 100.0))
    pairs.sort()
    pace = runs_out = None
    if len(pairs) >= 2:
        (e1, f1), (e2, f2) = pairs[-2], pairs[-1]
        if e2 > e1: pace = (f2 - f1) / ((e2 - e1) / 3600.0)
    if pace is not None and pace > 0: runs_out = now + (100.0 - pct) / pace * 3600
    if pts is None: return "-"
    jl = "-" if jobs_left is None else jobs_left
    ro = time.strftime("%m-%d %H:%MZ", time.gmtime(runs_out)) if runs_out else "-"
    pc = f"{pace:.1f}%/h" if pace is not None else "-"
    return f"{pts:.2f}pt/job {jl}j left out {ro} pace {pc}"

def lane_target(R, lane):
    """Per-lane quota target fraction: routing quota target when configured, else 50% of the plan window."""
    L = (R.get("lanes") or {}).get(lane) or {}; q = R.get("quota") if isinstance(R.get("quota"), dict) else {}
    for x in (L.get("quota_target"), L.get("target_pct"), L.get("target"), R.get("quota_target"), R.get("target_pct"), q.get("target_pct"), q.get("quota_target"), q.get("target"), q.get("flat_target")):
        try: v = float(x)
        except (TypeError, ValueError): continue
        return max(0.0, v / 100.0 if v > 1.5 else v)
    return 0.5

def brief_type(job, text):
    body = re.sub(r"^(\w+:[^\n]*\n)+", "", text)[:800].lower()
    if job.startswith("rv"): return "review"
    if re.search(r"\b(scan|survey|summari[sz]e|inventory|read-only|list every|catalog)\b", body): return "scan"
    if re.search(r"\b(plan|design|propose|outline|spec)\b", body) and not re.search(r"\b(implement|fix|add|build)\b", body): return "plan"
    return "review" if re.search(r"\breview\b", body) else "build"

VERDICT_LINE = re.compile(r"(?im)^\s*(?:\*\*|__)?VERDICT(?:\*\*|__)?\s*:")
COMMITS_RE = re.compile(r"\bcommits=(\d+)\b")
REPORT_LINE = re.compile(r"(?im)\b(?:output|outputs|artifact|report):\s*[`'\"]?([\w./-]+\.[A-Za-z0-9]+)")

def has_verdict(text):
    """True when the answer carries a VERDICT line (the review success definition)."""
    return bool(VERDICT_LINE.search(_tp.oc2_plain(text)))

def report_name(text):
    """The named report file a brief asks for (output:/report: line), or None."""
    m = REPORT_LINE.search(text or "")
    return m.group(1) if m else None

def brief_text_at(root, job):
    root = pathlib.Path(root or ROOT)
    for d in ("done", "taken", "queue", "queue-parked"):
        p = root / d / f"{job}.md"
        if p.exists():
            try: return p.read_text(errors="replace")
            except OSError: pass
    return ""

# ---- Claude Code session usage from ~/.claude/projects/*/*.jsonl (haiku lane and interactive sessions)
FLEET_PATTERNS = ("crss", "ph_", "ah_", "rb-", "rv-")   # the swarm's own project dirs

def fleet_project(name):
    """True when a Claude project dir name is one of the fleet's own (crss, ph_, ah_, rb-, rv-)."""
    return any(str(name or "").startswith(p) for p in FLEET_PATTERNS)

def swarmable_threshold(cfg):
    """The configured threshold under which a fleet project's output tokens per message keep it swarmable (None when unset)."""
    if not isinstance(cfg, dict): return None
    lanes = cfg.get("lanes")
    sources = [(cfg.get("swarmable"), ("out_per_msg", "max_out_per_msg", "out_per_msg_max", "threshold", "max_out")),
               (cfg, ("swarmable_out_per_msg", "swarmable_max_out_per_msg")),
               (cfg.get("quota"), ("swarmable_out_per_msg", "out_per_msg"))]
    if isinstance(lanes, dict):
        sources += [(lane, ("swarmable_out_per_msg", "out_per_msg", "swarmable_max_out_per_msg")) for lane in lanes.values()]
    for src, keys in sources:
        if isinstance(src, dict):
            for k in keys:
                v = src.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool): return float(v)
    return None

def project_swarmable(name, out_per_msg, cfg):
    """A fleet project stays swarmable while its output tokens per message stay under the configured threshold."""
    th = swarmable_threshold(cfg)
    return bool(fleet_project(name)) and th is not None and out_per_msg is not None and out_per_msg < th

FIX_CLASS = {"brief": "educate-agent", "swarm": "fix-swarm", "provider": "provider-ask", "host": "fix-swarm", "lane": "fix-swarm"}
def _not_expected_noop(a):
    likes = " OR ".join(f"coalesce({a}.brief_id,'') LIKE '{k}%'" for k in routing.NOOP_EXPECTED_KINDS)
    return f"NOT ({a}.cause='noop' AND ({likes}))"

def failures_report(now=None, days=7, limit=15):
    """Top repeated causes with an example brief and fix class, for FAILURES.tsv (rebuilt every 6 h)."""
    since = iso((now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=days)); con = connect()
    try:
        rows = con.execute(f"""SELECT cause, blame, count(*) n, group_concat(DISTINCT lane) lanes,
            (SELECT brief_id FROM failures f2 WHERE f2.cause=f.cause AND f2.blame=f.blame AND {_not_expected_noop('f2')} ORDER BY ts DESC LIMIT 1)
            FROM failures f WHERE ts >= ? AND coalesce(f.blame,'') != 'restart' AND {_not_expected_noop('f')} GROUP BY cause, blame HAVING n >= 2 ORDER BY n DESC, cause LIMIT ?""", (since, limit)).fetchall()
    finally: con.close()
    out = ["cause\tblame\tcount\tlanes\texample_brief_id\tfix_class"] + [f"{c}\t{b}\t{n}\t{l or ''}\t{ex or ''}\t{FIX_CLASS.get(b, 'fix-swarm')}" for c, b, n, l, ex in rows]
    return "\n".join(out) + "\n"

def _brief_cwd(job):
    for d in ("done", "taken", "queue", "queue-merged", "queue-parked"):
        try: txt = (ROOT / d / f"{job}.md").read_text(errors="replace")
        except OSError: continue
        if (m := re.match(r"cwd:\s*(\S+)", txt)): return m.group(1)
    return None


def _lines(name):
    try: return (ROOT / name).read_text().splitlines()
    except OSError: return []

def _ts(now): return iso(now.replace(second=0, microsecond=0))

def observe(now=None, lanes=None, fetch=None):
    """Sample lane_obs (taken/ + the last hour of STATUS rows) and the account flags; idempotent per (ts, lane). fetch(url, key) -> dict is the only network call."""
    now = now or dt.datetime.now(dt.timezone.utc); lanes = lanes if lanes is not None else _cfg_lanes()
    ev6 = list(status_events(now, 6)); cut = now - dt.timedelta(hours=1)
    last = {j: l for _t, l, j, *_ in ev6 if j != "-"}
    run = collections.Counter(last[p.stem] for p in (ROOT / "taken").glob("*.md") if p.stem in last)
    pinned = collections.Counter(m[1] for p in (ROOT / "queue").glob("*.md") if (m := re.search(r"^lane:\s*(\S+)", p.read_text(errors="replace")[:300], re.M)))
    o = collections.defaultdict(collections.Counter)
    for t, lane, job, e, det, _d in ev6:
        if t < cut: continue
        d, txt = o[lane], f"{e} {det}".lower()
        if e == "start": d["cur"] += 1; d["mx"] = max(d["mx"], d["cur"]); continue
        success = e in ("ok", "reviewed")   # a reviewed rv's detail is verdict prose, not error evidence
        if not success:
            d["r429"] += bool(re.search(r"(?<![0-9a-z])429(?![0-9a-z])|rate.?limit", txt)); d["quota"] += e == "quota" or "quota" in txt
            d["to"] += "rc=124" in txt or "timeout" in txt
        if success or e.startswith("fail") or e == "quota":
            d["cur"] = max(0, d["cur"] - 1)
            if re.search(r"rc=-(9|15)\b", e): continue
            d["ok"] += success; d["done"] += 1; d["perr"] += not success and cause(e, det, [], "") == "provider_error"
    con = connect(); ts = _ts(now)
    for lane, L in lanes.items():
        d = o.get(lane)
        if not (d or run.get(lane) or L.get("cap")): continue
        d = d or collections.Counter()
        con.execute("INSERT OR REPLACE INTO lane_obs (ts, lane, running, cap, queued_for_lane, max_parallel_seen, n_429, n_quota_hold, n_timeout, n_provider_err, ok, done) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, lane, run.get(lane, 0), L.get("cap"), pinned.get(lane, 0), max(d["mx"], run.get(lane, 0)), d["r429"], d["quota"], d["to"], d["perr"], d["ok"], d["done"]))
    con.commit(); accounts(con, now, lanes, fetch or _fetch); con.close()

def _fetch(url, key):
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key, "User-Agent": "swarm-telemetry"})
    return json.load(urllib.request.urlopen(req, timeout=30))

def accounts(con, now, lanes, fetch, every_h=6):
    """Fireworks suspendState per key (one GET per key per 6 h; a failure is logged as fetch_error, never retried inside the window). CREDIT_DEPLETED adds a status-ledger warning row."""
    ts, since, seen = _ts(now), iso(now - dt.timedelta(hours=every_h)), set()
    for lane, L in lanes.items():
        kf = L.get("key")
        con.commit()
        if not kf or "fireworks" not in (L.get("gateway", "") + L.get("base_url", "") + L.get("model", "")) or kf in seen: continue
        seen.add(kf)
        if con.execute("SELECT 1 FROM account_flag WHERE lane=? AND flag IN ('suspendState','fetch_error') AND ts>=?", (lane, since)).fetchone(): continue
        try:
            key = pathlib.Path(kf).expanduser().read_text().strip().split("=", 1)[-1].strip().strip("\"'")
            acc = (fetch("https://api.fireworks.ai/v1/accounts", key).get("accounts") or [{}])[0]; v = acc.get("suspendState") or acc.get("state") or "UNKNOWN"
        except Exception as ex:   # the class or HTTP code only: never the URL, header or key
            con.execute("INSERT OR IGNORE INTO account_flag (ts, lane, flag, value) VALUES (?,?,?,?)", (ts, lane, "fetch_error", getattr(ex, "code", type(ex).__name__))); continue
        prev = con.execute("SELECT value FROM account_flag WHERE lane=? AND flag='suspendState' ORDER BY ts DESC LIMIT 1", (lane,)).fetchone()
        con.execute("INSERT OR IGNORE INTO account_flag (ts, lane, flag, value) VALUES (?,?,?,?)", (ts, lane, "suspendState", v))
        con.commit()
        if v == "CREDIT_DEPLETED" and not (prev and prev[0] == v):
            sr.append(sr.status_file(ROOT), iso(now), "-", lane, "ACCOUNT CREDIT_DEPLETED: top up the Fireworks balance", "")
    con.commit()

def backfill_costs(con, lanes):
    """Price unpriced rows with the billing in force at their end (lane_hist); priced rows are never rewritten from today's routing."""
    up = []
    for jid, lane, ended, ti, to, cost, src, lst in con.execute("SELECT id, lane, ended, tokens_in, tokens_out, cost_usd, cost_source, list_usd FROM jobs WHERE cost_source IS NULL OR cost_source='unknown'").fetchall():
        h = lane_at(con, lane, ended)
        L = {**(_lane_cfg(lane, lanes.get(lane)) or {}), **{k: h[k] for k in ("billing", "plan_usd", "plan_period") if h.get(k) is not None}}
        if not L: continue
        rep = lst if lst is not None else cost if cost and cost > 0 else None
        new = job_cost(L, ti, to, rep)
        if new != (cost, src, lst): up.append((*new, jid))
    if up: con.executemany("UPDATE jobs SET cost_usd=?, cost_source=?, list_usd=?, prov=json_set(coalesce(prov,'{}'),'$.cost_source','repriced') WHERE id=?", up)
    con.execute("UPDATE jobs SET prov=json_set(coalesce(prov,'{}'),'$.cost_usd', CASE WHEN where_run='box' THEN 'estimate_upper' ELSE 'estimate_lower' END) "
                "WHERE cost_source='estimated' AND cost_usd>0 AND json_extract(coalesce(prov,'{}'),'$.cost_usd') IS NULL")   # no cache price: a bound
    return len(up)

def log_speed(rows, ts):
    con = connect()
    con.executemany("INSERT OR IGNORE INTO speed (ts, provider, model, n, med_tps, p90_tps, tokens, cost) VALUES (?,?,?,?,?,?,?,?)", [(ts, r["provider"], r["model"], r["n"], r["med_tps"], r["p90_tps"], r["tokens"], r["cost"]) for r in rows])
    con.commit(); con.close()

def log_step(step, wall_s, cpu_s):
    """One maintenance step's wall and CPU seconds, children included; `swarm sql "SELECT * FROM v_step"` reads them. Never fails the step."""
    if not db_path().exists(): return
    try:
        con = connect()
        try: con.execute("INSERT INTO step VALUES (?,?,?,?)", (_tp.iso(dt.datetime.now(dt.timezone.utc)), step, round(wall_s, 2), round(cpu_s, 2))); con.commit()
        finally: con.close()
    except sqlite3.Error: pass

def limits(lane):
    """(ok_parallel, onset_parallel) from lane_conc, or (None, None)."""
    try:
        r = connect(ro=True).execute("SELECT ok_parallel, onset_parallel FROM lane_conc WHERE lane=?", (lane,)).fetchone()
        return r or (None, None)
    except sqlite3.Error: return (None, None)

_tp.brief_reason = _brief
_tp._cfg_lanes = _cfg_lanes
_tv._cfg_lanes = _cfg_lanes
_forward(globals(), _tp, _tschema, _boxes, _export, _ingest)
_boxes._T = _export._T = _ingest._T = globals()
