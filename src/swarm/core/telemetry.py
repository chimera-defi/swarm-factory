"""The event store: telemetry.db (SQLite, WAL, git-ignored) is the source of truth for lane scorecards.
Tables: jobs, meter, tune, job_settings, lane_hist, lands; views lane_day/lane_model_day/lane_hour, settings_summary, v_provider/v_speed/v_cost/v_plan_use/v_failures/v_coverage.
Schema changes go through MIGRATIONS (PRAGMA user_version, backup telemetry.db.v<N>.bak); `swarm telemetry backfill` fills old rows NULL-only.
ingest() is idempotent and reads the status ledger, opencode.db (tokens and speed), tool/box logs, POOL_USAGE.tsv, POOL_TUNE.tsv and the runner's out/<job>.<lane>.json records; ingest_host() reads sar history into host_meter.
`swarm sql` opens read-only; scorecard.py exports to LANES.tsv, SPEED_SETTINGS.tsv and SETTINGS.tsv."""
import sqlite3
import collections, datetime as dt, json, pathlib, re, sqlite3, statistics, sys, time, types, urllib.request

from swarm.core import brief as _brief
from swarm.core import config as routing
from swarm.core import history as sr
from swarm.core import quota as _quota
from swarm.core.landing import proof as lp
from swarm.core.landing import restack as rebase
from swarm.core.landing import state as landing_state
from swarm.core.landing import review as _lr
from swarm.core.paths import ROOT, installed
from swarm.core import settings as _settings
from swarm.core import telemetry_parse as _tp
from swarm.core import tools
from swarm.core import telemetry_views as _tv
from swarm.core import telemetry_schema as _tschema
from swarm.core import telemetry_boxes as _boxes
from swarm.core import telemetry_host as _host
from swarm.core import telemetry_export as _export
from swarm.core import telemetry_ingest as _ingest
from swarm.core import task as _task
from swarm.core.telemetry_parse import iso, job_cost
from swarm.core.telemetry_schema import GAP_COVER, MIGRATIONS, _Median, migrate
from swarm.core.telemetry_ingest import status_events
from swarm.core.telemetry_views import (RESULTS, WAIT_CAUSES, TOKEN_CLASSES, REQUIRED,
    success_sql, not_restart_sql, restart_sql, _gw, provider_of, model_key, lineage_of, model_of, _eff_ok, _job_keys, _p90, _class_of, class_sql, live_success,
    coverage_alarms, results_split, lane_rows, lane_times_outcome, failure_rows, model_provider_rows, waste_day, WASTE_CAUSES)

OCDB = routing.site_path("opencode_db")
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
THINK_DEFAULT = "provider default"

def thinking_level(L, variant=None, req=None, tool=None):
    """Thinking level actually sent: the variant, a Devin model suffix, the lane effort, else its options.reasoningEffort; provider default when none."""
    L = L or {}
    if variant not in (None, "", "-"): return variant
    if tools.of(tool or L).effort_in_model and (m := re.search(r"-(minimal|low|medium|high|xhigh|max)$", req or "")): return m[1]
    for v in (L.get("effort"), (L.get("options") or {}).get("reasoningEffort")):
        if v in EFFORTS: return v
    return THINK_DEFAULT

def plan_name(provider, billing, usd, period):
    if billing == "plan" and usd: return f"{provider} ${float(usd):g}/{period or 'month'}"
    return billing if billing in ("payg", "free", "promo") else "unknown"

def lane_meta(lane, L):
    L = L or {}
    pk, billing, usd = provider_of(lane, L), L.get("billing"), L.get("plan_usd")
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
    cond = " AND outcome IS NULL" if "outcome" in {r[1] for r in con.execute("PRAGMA table_info(lands)")} else ""   # before _m25 every lands row counts
    want = f"(id IN (SELECT job_row_id FROM lands WHERE job_row_id IS NOT NULL{cond}))"
    con.execute(f"UPDATE jobs SET landed={want} WHERE coalesce(landed,0) != {want}")

def _land_tasks(con, tips=None):
    """A proven landing by any route (train, hand or PR merge) closes its task with its source branch, source commit and landed commit. tips: {brief: lane tip}, read before the write lock, for a job that recorded no commit."""
    rows = con.execute("""SELECT l.brief_id, l.merge_sha, coalesce(l.proof_ts, l.ts) ts, l.branch,
        coalesce((SELECT j.head_sha FROM jobs j WHERE j.id=l.job_row_id AND j.head_sha<>''),
                 (SELECT j.head_sha FROM jobs j WHERE j.brief_id=l.brief_id AND j.head_sha<>'' ORDER BY j.ended DESC, j.rowid DESC LIMIT 1))
        FROM lands l WHERE l.basis='proof'""").fetchall()
    con.executemany("""UPDATE task SET state='landed', step='merged', branch=coalesce(nullif(?,''), branch),
        source_sha=coalesce(?, source_sha), landed_sha=coalesce(?, landed_sha), changed=?
        WHERE id=? AND (state='archived' OR (state='closed' AND step='ended') OR (state='open' AND step='built' AND changed<=?))""",
        [(branch, src or (tips or {}).get(brief), sha, ts, _task.canonical(brief), ts) for brief, sha, ts, branch, src in rows])

def _outcome(con, brief, ref, claimed):
    """What a proven landing counts as (lands.outcome): 'no change' when the credited job's commit is its own base, 'duplicate' when that commit already landed under another brief (or earlier in this batch), else None = landed."""
    head, base = ref[3] or "", ref[4] or ""
    if head and head == base: return "no change"
    if not head: return None
    if head in claimed or con.execute("SELECT 1 FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE j.head_sha=? AND l.brief_id<>? AND l.outcome IS NULL", (head, brief)).fetchone():
        return "duplicate"
    claimed.add(head)

def _commit_minute(cwd, sha):
    """The merge commit's own committer time as lands.ts stores it (UTC, minute), else None when git does not have the sha."""
    if not sha: return None
    out = rebase.git(cwd, "show", "-s", "--format=%cI", sha)
    try: return dt.datetime.fromisoformat(out.strip()).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    except Exception: return None


def lands_backfill_ts(con, root=None):
    """Old lands rows keep the proof time in lands.ts; where git has the merge commit (merge_sha), record its commit time as the merge time."""
    filled = 0
    for brief, repo, sha, ts, branch in con.execute("SELECT brief_id, repo, merge_sha, ts, branch FROM lands WHERE coalesce(merge_sha,'')<>''").fetchall():
        cwd = str(pathlib.Path(repo).expanduser()) if repo else str(root or ROOT)
        if branch and (ref := lp.lane_ref(cwd, branch)) and rebase.git(cwd, "rev-parse", "--verify", "-q", ref) == sha: continue   # fast-forwarded: no merge commit to date it by
        mt = _commit_minute(cwd, sha)
        if mt and mt != ts:
            con.execute("UPDATE lands SET ts=? WHERE brief_id=?", (mt, brief)); filled += 1
    return filled


_REPO_LANDING = {}   # repo key -> (default branch, lane heads merged into it, lane tips): read once per process, dropped on a git write

def _default_branch_in_pass(cwd):
    """config.default_branch, using the pass's refs read and running only the symbolic-ref/ancestry git reads the answer really needs."""
    if not lp.pass_active(): return rebase.default_branch(cwd)
    ref = rebase.git(cwd, "symbolic-ref", "--short", "-q", "refs/remotes/origin/HEAD") or ""
    if not ref:
        ref = next((f"origin/{b}" for b in ("main", "master") if lp._rev(cwd, f"origin/{b}")), "")
    name = ref.removeprefix("origin/") if ref else ""
    local = next((b for b in (name, "main", "master") if b and lp._rev(cwd, "refs/heads/" + b)), "")
    if ref:
        if local:
            lsha, rsha = lp._rev(cwd, "refs/heads/" + local), lp._rev(cwd, ref)
            if lsha != rsha and rebase._g(cwd, "merge-base", "--is-ancestor", local, ref)[0] == 0:
                return ref
        else:
            return ref
    if local or ref: return local or ref
    return rebase.git(cwd, "symbolic-ref", "--short", "-q", "HEAD") or "HEAD"


class _MergedLanes:
    """Lazy merged-lane membership for one repo: most unlanded lineages have no branch tip at all, so they never need this scan."""
    def __init__(self, cwd, main):
        self.cwd, self.main, self._refs = cwd, main, None
    def __contains__(self, ref):
        if self._refs is None:
            try: self._refs = frozenset((rebase.git(self.cwd, "for-each-ref", f"--merged={self.main}", "--format=%(refname:short)", "refs/heads/lane/") or "").split())
            except Exception: self._refs = frozenset()
        return ref in self._refs


def _repo_landing(cwd):
    key = lp.repo_key(cwd) if pathlib.Path(cwd).is_dir() else ""
    if not key: return None, frozenset(), {}
    got = _REPO_LANDING.get(key)
    if got is None:
        try:
            main = _default_branch_in_pass(cwd)
            got = (main, _MergedLanes(cwd, main), lp.lane_tips(cwd))
        except Exception: got = (None, frozenset(), {})
        _REPO_LANDING[key] = got
    return got

routing.FORGET_REPO.append(lambda repo, *a: _REPO_LANDING.clear())

def credit_lands(con, root=None, now=None, briefs=None, cwds=None):
    """One lands row per brief lineage on positive landed_proof for a lane/<job>-swarm branch; without briefs, recent unlanded lineages."""
    with lp.ref_pass():   # refs read once per repo for the pass: the per-lineage git proofs repeat the same lookups
        return _credit_lands(con, root, now, briefs, cwds)


def _credit_lands(con, root=None, now=None, briefs=None, cwds=None):
    root = pathlib.Path(root or ROOT); now = now or dt.datetime.now(dt.timezone.utc); cwds = cwds or {}
    q = "SELECT DISTINCT brief_id FROM jobs WHERE brief_id IS NOT NULL AND brief_id NOT IN (SELECT brief_id FROM lands)"
    todo = [r[0] for r in con.execute(q + ("" if briefs is not None else " AND ended>=?"), () if briefs is not None else (iso(now - dt.timedelta(days=7)),))]
    if briefs is not None: todo = [b for b in todo if b in set(briefs)]
    new, seen, srcs, claimed = [], {}, {}, set()
    def repo_of(cwd):
        """(default branch, lane branches inside it, every lane's tip), read once per repo however many worktrees name it."""
        return _repo_landing(cwd)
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
                if not (tip and lp.landed_trio(root, cwd, br, tip, main)[2]): continue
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
        trio = lp.landed_trio(root, cwd, br, tip, main) if tip else ("", "", "", "")
        merge = (rebase.git(cwd, "rev-list", "--merges", "--ancestry-path", "--reverse", f"{ref}..{main}") or "").split("\n")[0]
        if rebase._g(cwd, "merge-base", "--is-ancestor", ref, main)[0]: merge = lp.landing(root, cwd, br, tip, main)[0] or trio[2]   # rebased: the train's merge, else git proof alone
        elif not merge: merge = trio[2]   # tip on main, or squash/copied landing: the landed commit on main
        repo = rebase.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir") or None
        ref = next((r for r in rows if r[0] == row), None) or next((r for r in rows if r[1] == job), rows[0])
        new.append((brief, repo, br, merge or None, row, "proof", (merge != tip and _commit_minute(cwd, merge)) or _ts(now), _ts(now), _outcome(con, brief, ref, claimed))); srcs[brief] = tip or None   # a tip's own date is when it was written, not when it landed
    # written only now, so no git call runs while the write lock is held
    added = con.executemany("INSERT OR IGNORE INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts, proof_ts, outcome) VALUES (?,?,?,?,?,?,?,?,?)", new).rowcount if new else 0
    _sync_landed(con); _land_tasks(con, srcs)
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
        con.execute("INSERT OR IGNORE INTO lands (brief_id, job_row_id, basis, ts, proof_ts) VALUES (?,?,'legacy',?,?)", (brief, row, _ts(now), _ts(now)))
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

def success_by_day(lane=None, days=7):
    """Read-only wrapper for `swarm stats`: live_success over telemetry.db for the last days."""
    con = connect(ro=True)
    try: return live_success(con, days=days, lane=lane)
    finally: con.close()

def connect(ro=False, path=None, timeout=30):
    p = pathlib.Path(path or ROOT / "telemetry.db")
    con = _task.connect(p, timeout=timeout, ro=ro, isolation_level="", schema=False)
    con.create_aggregate("median", 1, _Median)
    if not ro and not migrate(con, p, globals()):
        con.close(); raise sqlite3.OperationalError("telemetry.db not migrated (locked): retry next tick")
    return con

FRESH_INGEST_S = 45 * 60   # a report read skips ingest while the last completed ingest (the stamp) is this recent; the ops tick keeps it current
SLOW_INGEST_S = 10   # only a slow ingest is worth skipping: where it is cheap, a read still takes in the job that just finished

def ready():
    """Before a report reads: create the store on first use, and take in finished jobs when the status ledger changed and the last ingest is stale; the ops telemetry tick ingests every pass on a live swarm."""
    if not installed():
        if db_path().exists(): return
        raise SystemExit(f"no telemetry in {ROOT} yet")
    def read(path, value):
        try: return value(path)
        except (OSError, ValueError): return 0
    written, stamp = lambda p: p.stat().st_mtime, ROOT / _ingest.STAMP
    last = read(stamp, written)
    ledger = read(sr.status_file(ROOT), written)
    if db_path().exists() and ledger <= last: return
    if db_path().exists() and last and time.time() - last < FRESH_INGEST_S and read(stamp, lambda p: float(p.read_text())) > SLOW_INGEST_S:
        print(f"telemetry data is {int((time.time() - last) / 60)} min old; newer ledger rows wait for the ops tick", file=sys.stderr)
        return
    with _ingest.ingest_lock(ROOT) as locked:
        if not locked: return   # another reader or the ops pass is already ingesting: show what is recorded now
        try: _ingest.ingest(); _ingest.ingest_failures()
        except sqlite3.OperationalError as e: print(f"telemetry is busy ({e}): showing what is already recorded", file=sys.stderr)

def db_path(root=None):
    """The unified telemetry db path: root (or this module's ROOT) / telemetry.db."""
    return pathlib.Path(root or ROOT) / "telemetry.db"

def record_usage(kind, verb, seconds=0.0, failed=False):
    """Add one run to command_usage as a daily total; never raises and never waits: a missing, busy or old db is skipped at once."""
    try:
        p = db_path()
        if not p.exists(): return
        con = sqlite3.connect(f"file:{p}?mode=rw", uri=True, timeout=0)
        try:
            if con.execute("PRAGMA user_version").fetchone()[0] < len(_tschema.MIGRATIONS): return
            day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
            con.execute("INSERT INTO command_usage (day, kind, verb, runs, seconds, failures) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(day, kind, verb) DO UPDATE SET runs=runs+1, seconds=seconds+excluded.seconds, failures=failures+excluded.failures",
                        (day, kind, str(verb)[:64], 1, float(seconds or 0), int(bool(failed))))
            con.commit()
        finally: con.close()
    except sqlite3.Error: pass

def usage_rows(days=30):
    """Daily command and duty totals over the last days, most used first; empty when the db has no usage table yet."""
    try:
        con = open_ro()
        try:
            since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
            return con.execute("SELECT kind, verb, sum(runs) runs, round(sum(seconds), 1) seconds, sum(failures) failures "
                               "FROM command_usage WHERE day>=? GROUP BY kind, verb ORDER BY runs DESC, seconds DESC", (since,)).fetchall()
        finally: con.close()
    except sqlite3.Error: return []

def open_ro(root=None, path=None):
    """Read-only connection to the unified telemetry db: never migrates, never writes (the reports' one opener)."""
    return connect(ro=True, path=path or db_path(root))

def ingest_meter_readings(con, root, lanes, now=None):
    """Store every quota/spend reading the swarm keeps outside telemetry.db into meter: METERS.md dated lines,
    meters.json operator/reset rows and provider_costs.tsv balance/spend rows (POOL_USAGE and the QUOTA_CHROME report
    are stored by their own writers). Idempotent; a quota row for an unknown provider is skipped, and a spend row with no lane is kept under its provider name."""
    root = pathlib.Path(root); now = now or dt.datetime.now(dt.timezone.utc); nts = now.timestamp()
    ins = "INSERT OR IGNORE INTO meter (ts, lane, window, used_frac, remaining, spend) VALUES (?,?,?,?,?,?)"
    def row(ts, lane, win, frac=None, rem=None, spend=None):
        try: con.execute(ins, (ts, lane, win, frac, rem, spend))
        except sqlite3.Error: pass
    gw_of = {((L or {}).get("gateway") or k): k for k, L in lanes.items()}
    def iso_of(raw, default=None):
        t = float(raw) if isinstance(raw, (int, float)) and raw else _quota._ts(raw, nts) if raw is not None else default
        t = default if t is None else t
        return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t)) if t is not None else None
    try: mtext = (root / "METERS.md").read_text(errors="replace")
    except OSError: mtext = ""
    for line in mtext.splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#"): continue
        head = parts[0]; lane = head if head in lanes else gw_of.get(head)
        if not lane: continue
        m = _quota.go_meter(None, now=nts, text=line) if head == "go" else _quota.meter_line(line, nts)
        if not m or not m.get("dated") or m.get("at") is None: continue
        at = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(m["at"]))
        for k, v in (m.get("used") or {}).items():
            try: f = float(v)
            except (TypeError, ValueError): continue
            row(at, lane, k, round(f / 100.0, 6), round(max(0.0, 1 - f / 100.0), 6) if f <= 100 else None)
    try: d = json.loads((root / "meters.json").read_text())
    except (OSError, ValueError): d = {}
    for lane, rec in (d or {}).items():
        if lane not in lanes or not isinstance(rec, dict) or rec.get("source") not in ("operator", "reset"): continue
        at = iso_of(rec.get("at", rec.get("ts")), nts)
        wins = rec.get("windows"); items = []
        if isinstance(wins, dict) and wins: items = list(wins.items())
        elif isinstance(wins, list) and wins: items = [((v.get("kind") if isinstance(v, dict) else None), v) for v in wins if isinstance(v, dict)]
        if not items and rec.get("used_pct", rec.get("pct")) is not None:
            kind = next((w.get("kind") for w in ((lanes.get(lane) or {}).get("windows") or [])), None) or "monthly"
            items = [(kind, rec)]
        for k, v in items:
            vv = v if isinstance(v, dict) else {}
            pct = vv.get("used_pct", vv.get("pct")) if vv else rec.get("used_pct", rec.get("pct"))
            try: f = float(pct)
            except (TypeError, ValueError): continue
            row(at, lane, k or "monthly", round(f / 100.0, 6), round(max(0.0, 1 - f / 100.0), 6) if f <= 100 else None)
    try: ptext = (root / "provider_costs.tsv").read_text(errors="replace")
    except OSError: ptext = ""
    try: gateways = _settings.get("telemetry.provider_gateways", routing.load() or {})
    except (Exception, SystemExit): gateways = _settings.SETTINGS["telemetry.provider_gateways"][0]
    for l in ptext.splitlines():
        p = l.split("\t")
        if len(p) != 5: continue
        ts, prov, metric, val, _src = p
        lane = prov if prov in lanes else next((k for k, L in lanes.items() if ((L or {}).get("gateway") or "") == prov or provider_of(k, L) == prov or (prov in gateways and str((L or {}).get("gateway") or "").lower() == str(gateways[prov]).lower())), None)
        day_spend = prov.endswith("_day") and re.fullmatch(r"\d{4}-\d\d-\d\d", metric) is not None
        spendish = day_spend or any(s in metric.lower() for s in ("usd", "balance", "spend", "credit"))
        if not lane and spendish and not metric.endswith(("_used_pct", "_remaining_pct", "_resets_at")): lane = prov   # agent37 and agent37_day are providers, not lanes; unknown-provider quota stays skipped
        if not lane: continue
        try: v = float(val)
        except ValueError: continue
        t = _quota._ts(ts, nts)
        if t is None: continue
        ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))
        if metric.endswith("_used_pct"): row(ts, lane, metric[3:-9] if metric.startswith("go_") else metric[:-9], round(v / 100.0, 6), round(max(0.0, 1 - v / 100.0), 6) if v <= 100 else None)
        elif spendish: row(ts, lane, metric, None, None, round(v, 6))

def finish_open_owner(root, name, job):
    """Job-finish open branch with its owner: the task row read and write core/landing asks for, here because only this module opens telemetry.db."""
    try:
        db = db_path(root)
        tid = job or _task.canonical(str(name).removeprefix("lane/").removesuffix("-swarm"))
        now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
        con = _task.connect(db, timeout=10)
        try:
            row = con.execute("SELECT id, owner, branch FROM task WHERE id=? OR branch=?", (_task.canonical(tid), name)).fetchone()
            if row is not None:
                con.execute("UPDATE task SET owner=COALESCE(owner,?), branch=COALESCE(branch,?),"
                            " state=CASE WHEN state='closed' THEN 'open' ELSE state END,"
                            " step=CASE WHEN state='closed' THEN 'built' ELSE step END, changed=? WHERE id=?",
                            (job, name, now, row[0]))
            else:
                con.execute("INSERT INTO task(id, ask, project, kind, state, step, why, owner, until, branch, source_sha, landed_sha, replaced_by, created, changed)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (_task.canonical(tid), "", "", "build", "open", "built", "finish state", job, None, name, None, None, None, now, now))
            con.commit()
        finally:
            con.close()
    except sqlite3.Error: pass

def query(sql, args=()):   # read-only: the `swarm sql` path
    con = connect(ro=True); con.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)   # ATTACH would create a file even here
    try:
        cur = con.execute(sql, args); return [d[0] for d in cur.description], cur.fetchall()
    finally: con.close()

def _payg_provider(provider=None):
    """The provider key whose pay-as-you-go spend is taken from served jobs (spend.no_balance_provider)."""
    return _settings.get("spend.no_balance_provider") if provider is None else provider

def _zen_payg_lanes(con, provider=None):
    """Lanes whose latest lane_hist entry is the pay-as-you-go provider without a balance API."""
    provider = _payg_provider(provider)
    if not provider: return set()
    try:
        latest = con.execute("SELECT lane, provider_key, billing FROM lane_hist h WHERE ts=(SELECT max(ts) FROM lane_hist x WHERE x.lane=h.lane)").fetchall()
    except sqlite3.Error: return set()
    return {lane for lane, pk, b in latest if pk == provider and b == "payg"}

def zen_days(root=None, provider=None):
    """[(UTC day, usd)] of served-job spend for the pay-as-you-go provider without a balance API, from recorded job cost in the telemetry store."""
    provider = _payg_provider(provider)
    if not provider or not db_path(root).exists(): return []
    try: con = open_ro(root)
    except sqlite3.Error: return []
    try:
        lanes = _zen_payg_lanes(con, provider)
        ph = ",".join("?" * len(lanes)) or "NULL"
        rows = con.execute(f"SELECT substr(ended,1,10), cost_usd FROM jobs WHERE ended IS NOT NULL AND cost_usd IS NOT NULL "
                           f"AND cost_source<>'unknown' AND billing='payg' AND (provider_key=? OR lane IN ({ph}))",
                           (provider, *lanes)).fetchall()
    except sqlite3.Error: return []
    finally: con.close()
    days = {}
    for d, c in rows:
        if d: days[d] = days.get(d, 0.0) + (c or 0.0)
    return [(d, round(v, 6)) for d, v in sorted(days.items())]

def zen_unpriced_days(root=None, provider=None):
    """[(UTC day, jobs)] of served pay-as-you-go jobs without a balance API that have no recorded cost."""
    provider = _payg_provider(provider)
    if not provider or not db_path(root).exists(): return []
    try: con = open_ro(root)
    except sqlite3.Error: return []
    try:
        lanes = _zen_payg_lanes(con, provider)
        ph = ",".join("?" * len(lanes)) or "NULL"
        rows = con.execute(f"SELECT substr(ended,1,10), count(*) FROM jobs WHERE ended IS NOT NULL "
                           f"AND (cost_usd IS NULL OR cost_source='unknown') AND billing='payg' AND (provider_key=? OR lane IN ({ph})) "
                           f"GROUP BY 1", (provider, *lanes)).fetchall()
    except sqlite3.Error: return []
    finally: con.close()
    return [(d, n) for d, n in sorted(rows) if d]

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
    row = q(f"SELECT count(*) FROM jobs WHERE lane=? AND ended>=? AND ended<=? AND {_tv.not_restart_sql()}", (lane, stamp(start), stamp(read_at)))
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

REVIEW_ID_PREFIXES = ("rv", "hamster-rv", "sec-", "hunt-")
_HEADERS_RE = re.compile(r"((?:\w+:[^\n]*\n)+)")
_ORIGINAL_BRIEF_RE = re.compile(r"\nOriginal brief:\n")
RESOLVER_ID_PREFIXES = ("res-", "resb-", "rb-", "rbb-")
_CHANGE_RE = re.compile(r"(?:^|[.!?]\s+)(?:please\s+)?(?:implement|fix|add|build)\b", re.I)
_FIRST_REVIEW_RE = re.compile(r"^(?:\d+[.)]\s*)?(?:please\s+|kindly\s+)?(?:re-)?review\b|^audit\b", re.I)
_CODE_EXT_RE = re.compile(r"\.(?:py|js|ts|tsx|jsx|go|rs|c|h|cc|cpp|hpp|sh|bash|zsh|rb|java|kt|swift|cs|php|pl|lua|sql|html|css|scss|vue|svelte|ex|exs|erl|hs|ml)\b", re.I)
_EDIT_ASK_RE = re.compile(r"\b(?:edit|change|update|modify|patch|rewrite)\b", re.I)
_COMMIT_ASK_RE = re.compile(r"\bcommit(?:ted)?\b", re.I)

def _paths_code(headers):
    for line in (headers or "").splitlines():
        m = re.match(r"paths:\s*(.*)", line, re.I)
        if m and _CODE_EXT_RE.search(m.group(1)): return True
    return False

def brief_type(job, text):
    job, pos = str(job or ""), 0
    while True:
        hm = _HEADERS_RE.match(text, pos)
        headers = hm.group(1) if hm else ""
        body = text[pos + len(headers):][:800]
        first = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
        m = _ORIGINAL_BRIEF_RE.search(text, pos) if first.startswith("Continue ") else None
        if not m: break
        pos = m.end()
        job = re.sub(r"(?:-cont|-retry\d*|-rq\d*)+$", "", job)
    if job.startswith(REVIEW_ID_PREFIXES): return "review"
    if job.startswith(RESOLVER_ID_PREFIXES): return "build"
    frame = re.search(r"(?mi)^frame:[ \t]*(\w+)", headers)
    if frame and frame[1].lower() in ("build", "review", "rv", "scan", "plan"): return "review" if frame[1].lower() == "rv" else frame[1].lower()
    if re.search(r"(?mi)^by:[ \t]*review-fix\b", headers): return "build"
    if _FIRST_REVIEW_RE.search(first): return "review"
    if _CHANGE_RE.search(first) or _paths_code(headers): return "build"
    low = body.lower()
    if _EDIT_ASK_RE.search(low) and (_CODE_EXT_RE.search(body) or _COMMIT_ASK_RE.search(low)): return "build"
    if re.search(r"\b(scan|survey|summari[sz]e|inventory|read-only|list every|catalog)\b", low): return "scan"
    if re.search(r"\b(plan|design|propose|outline|spec)\b", low) and not re.search(r"\b(implement|fix|add|build)\b", low): return "plan"
    return "build"

VERDICT_LINE = re.compile(r"(?im)^\s*(?:\*\*|__)?VERDICT(?:\*\*|__)?\s*:")
_VERDICT_TEMPLATE = re.compile(r"(?i)\b(?:land|fix|drop)\s*[|/]\s*(?:land|fix|drop)\b")
_VERDICT_INLINE = re.compile(r"""(?i)(?<![\w'"`])(?:\*\*|__)?verdict(?:\*\*|__)?\s*:\s*[\s*_`]*(?:\*\*|__)?(land|fix|drop)\b""")
_VERDICT_BARE_UP = re.compile(r"(?m)^[\s*_`#>\-]*(?:\*\*|__)?(?:LAND|FIX)(?:\*\*|__)?\b(?:\s*[—–:.,!\-]|\s+`?[0-9a-f]{7,40}\b|\s*$)")
_VERDICT_BARE_LOW = re.compile(r"(?m)^[\s*_`#>\-]*(?:land|fix)\b\s*(?:[—–]|\s+`?[0-9a-f]{7,40}\b)")
_VERDICT_PASS = re.compile(r"(?mi)^[\s*_`#>\-]*(?:\*\*)?PASS(?:\*\*)?\b[\s:,\-]*`?[0-9a-f]{7,40}\b")
_VERDICT_MERGE = re.compile(r"(?mi)^[\s*_`#>\-]*(?:\*\*)?MERGE OK\b")
_VERDICT_ASK = re.compile(r"(?i)^\s*(?:[-*]\s*)?(?:verdict|report)\b.*\b(?:max|under|at most|~|lines?|starting|first line|within)\b")
COMMITS_RE = re.compile(r"\bcommits=(\d+)\b")
REPORT_LINE = re.compile(r"(?im)^(?![ \t]{2,}).*?(?<![\w/-])(?:output|outputs|artifact|report):\s*[`'\"]?([\w./-]+\.[A-Za-z0-9]+)")

_VERDICT_HEADING = re.compile(r"(?i)^\s*[*_`#>\-]*\s*(?:(?:final|review|overall)\s+)?verdict\b\s+\S")

def _verdict_template_line(line):
    """A brief's own verdict instruction, alternation template or a prose heading ('Verdict per commit...'), never a reviewer's verdict."""
    if _VERDICT_TEMPLATE.search(line) or (_VERDICT_ASK.match(line) and not _VERDICT_INLINE.search(line)): return True
    return bool(_VERDICT_HEADING.match(line) and not re.match(r"(?i)^\s*[*_`#>\-]*\s*(?:(?:final|review|overall)\s+)?verdict\s+(?:land|fix|drop)\b", line))

def has_verdict(text):
    """True when the answer carries a verdict: a VERDICT line the landing parser accepts, an inline Verdict: land/fix/drop, LAND/FIX/land/fix <sha> at line start, PASS <sha>, or MERGE OK (not brief templates, code, quotes or diff removals)."""
    plain = _tp.ANSI_RE.sub("", _tp.worker_text(text))
    lines = plain.splitlines()
    own = [ln for ln in lines if not _verdict_template_line(ln)]
    body = "\n".join(own)
    if VERDICT_LINE.search(body) or _lr.review_outcome(body)[0]: return True
    for line in own:
        if re.match(r"^\s*[+-](?=\S)", line) or re.match(r"^\s*>", line): continue
        if (_VERDICT_INLINE.search(line) or _VERDICT_BARE_UP.search(line) or _VERDICT_BARE_LOW.search(line)
                or _VERDICT_PASS.search(line) or _VERDICT_MERGE.search(line)):
            return True
    return False

def report_name(text):
    """The named report file a brief asks for (output:/report: line), or None."""
    m = REPORT_LINE.search(text or "")
    return m.group(1) if m else None

def brief_text_at(root, job):
    return landing_state.brief_text(root or ROOT, job, dirs=("done", "taken", "queue", "queue-merged", "queue-parked"))

# ---- Claude Code session usage from ~/.claude/projects/*/*.jsonl (Claude lanes and interactive sessions)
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
        if (m := re.match(r"cwd:\s*(\S+)", landing_state.brief_text(ROOT, job, dirs=(d,)))): return m.group(1)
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
    queue_total = sum(1 for _ in (ROOT / "queue").glob("*.md"))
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
        con.execute("INSERT OR REPLACE INTO lane_obs (ts, lane, running, cap, queued_for_lane, queue_total, max_parallel_seen, n_429, n_quota_hold, n_timeout, n_provider_err, ok, done) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, lane, run.get(lane, 0), L.get("cap"), pinned.get(lane, 0), queue_total, max(d["mx"], run.get(lane, 0)), d["r429"], d["quota"], d["to"], d["perr"], d["ok"], d["done"]))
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

def _plan_list_prices(con):
    """List price of plan-billed jobs whose model is in prices.models."""
    prices = _settings.get("prices.models")
    if not prices: return 0
    fresh, cache, out = token_parts_sql()
    rows = con.execute(f"""SELECT id, coalesce(model_res, model), {fresh}, {cache}, {out}
        FROM jobs WHERE cost_source='plan' AND list_usd IS NULL
        AND coalesce(tok_cache_write,0)=0""")
    filled = 0
    for jid, model, ti, cr, to in rows:
        rates = _tp.claude_rate(model)
        if not rates: continue
        lane = dict(billing="plan", price_in=rates[0], price_cache_read=rates[3], price_out=rates[1])
        _, _, price = job_cost(lane, ti, to, cache_read=cr)
        filled += _ingest.enrich(con, jid, {"list_usd": price}, "computed")
    return filled

def backfill_costs(con, lanes):
    """Price unpriced rows with the billing in force at their end (lane_hist); priced rows are never rewritten from today's routing."""
    up = []
    for jid, lane, ended, ti, to, cost, src, lst in con.execute("SELECT id, lane, ended, tokens_in, tokens_out, cost_usd, cost_source, list_usd FROM jobs WHERE cost_source IS NULL OR cost_source='unknown'").fetchall():
        h = lane_at(con, lane, ended)
        L = {**(lanes.get(lane) or {}), **{k: h[k] for k in ("billing", "plan_usd", "plan_period") if h.get(k) is not None}}
        if not L: continue
        rep = lst if lst is not None else cost if cost and cost > 0 else None
        new = job_cost(L, ti, to, rep)
        if new != (cost, src, lst): up.append((*new, jid))
    if up: con.executemany("UPDATE jobs SET cost_usd=?, cost_source=?, list_usd=?, prov=json_set(coalesce(prov,'{}'),'$.cost_source','repriced') WHERE id=?", up)
    con.execute("UPDATE jobs SET prov=json_set(coalesce(prov,'{}'),'$.cost_usd', CASE WHEN where_run='box' THEN 'estimate_upper' ELSE 'estimate_lower' END) "
                "WHERE cost_source='estimated' AND cost_usd>0 AND json_extract(coalesce(prov,'{}'),'$.cost_usd') IS NULL")   # no cache price: a bound
    return len(up) + _plan_list_prices(con)

def log_speed(rows, ts):
    con = connect()
    con.executemany("INSERT OR IGNORE INTO speed (ts, provider, model, n, med_tps, p90_tps, tokens, cost) VALUES (?,?,?,?,?,?,?,?)", [(ts, r["provider"], r["model"], r["n"], r["med_tps"], r["p90_tps"], r["tokens"], r["cost"]) for r in rows])
    con.commit(); con.close()

def ingest_host(root=None, now=None, sar_dir=None, host=None, runner=None):
    """Read-only sar/sysstat history into host_meter (called by the telemetry tick timer; 0 when sar/files are absent)."""
    con = connect()
    try:
        n = _host.ingest(con, root=root or ROOT, now=now, sar_dir=sar_dir, host=host, runner=runner); con.commit(); return n
    finally: con.close()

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
_owners = {}
for _mod in (_tp, _tschema, _boxes, _host, _export, _ingest):   # the moved modules' names, one snapshot in this module's globals
    for _name, _value in vars(_mod).items():
        if _name.startswith("__") or _name == "annotations" or isinstance(_value, types.ModuleType): continue
        globals().setdefault(_name, _value)
        _owners.setdefault(_name, []).append(_mod)
for _name, _mods in _owners.items():
    if len(_mods) > 1: globals()[_name] = vars(_mods[-1])[_name]   # a shared name keeps the last owner's, as before
del _mod, _name, _value, _owners
_boxes._T = _export._T = _ingest._T = globals()
