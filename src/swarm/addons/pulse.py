"""swarm pulse: collect and render the one-screen swarm picture."""
from __future__ import annotations
import logging

import argparse
import bisect
import collections
import sqlite3
import datetime as dt
import json
import math
import os
import pathlib
import re
import select
import sys
import subprocess
import time
from swarm.boxes import providers
from swarm.core import history as sr
from swarm.core import release, settings, tools as _tools, telemetry_views as _tv
from swarm.core.landing.restack import _active_holds, _branch_aliases
from swarm.core.landing.state import json_read as _json_read, json_write as _json_write, read_cache as _read_cache

from .reports import PLAN_PERIOD_DAYS, PULSE, UTC, columns, flat_lane, fmt_tokens, iso_minute, job_cost_rollup, median, month_day_time, parse_day, parse_ts, plan_cost, plan_renewal, quota_report_rows, quota_row, row, rows, scalar, study_lines
from .unlanded import done_unlanded, done_unlanded_line
from .weekly import weekly_lines, weekly_trend
from .daily import _default_branch, _merged_lines

# ---- ASKS 1220 ratios: tokens (cache reads included) per landed job, per commit, per good source line
GOOD_SKIP_DIR = re.compile(r"(^|/)(vendor|node_modules|third_party|dist|build|generated|data)/", re.I)
GOOD_SKIP_FILE = re.compile(r"(\.(lock|csv|tsv|jsonl|db|sqlite|parquet)$|(package|npm|yarn|pnpm|poetry|Cargo|uv|composer|Gem|Pipfile)[-.]lock)", re.I)
GOOD_SOURCE_EXT = {"py", "js", "mjs", "cjs", "ts", "tsx", "jsx", "go", "rs", "sh", "sol", "c", "cc", "cpp", "h", "hpp", "css", "html", "sql", "swift", "kt", "java", "rb", "cs", "gd", "lua", "astro", "svelte", "vue"}
GOOD_PATHSPEC = [f":(icase)*.{ext}" for ext in sorted(GOOD_SOURCE_EXT)]
def _git_text(root, *args):
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(root, *args, text=True, timeout=60, unavailable=subprocess.CompletedProcess(args, 124, "", "git unavailable"))
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def _good_file(path):
    """True when an added line of this path counts as a good source line: a source-code extension, not generated, vendored, data or lock."""
    if GOOD_SKIP_DIR.search("/" + str(path).replace("\\", "/")): return False
    if GOOD_SKIP_FILE.search(str(path)): return False
    return str(path).rsplit(".", 1)[-1].lower() in GOOD_SOURCE_EXT if "." in str(path) else False


_LOG_HEAD = re.compile(r"(?m)^(?=\x01[0-9a-f]{40,64} \d+$)")
_HEAD_LINE = re.compile(r"\x01([0-9a-f]{40,64}) (\d+)$")


def _good_lines_detail(root, now, days=8, branch=None):
    """(good lines by UTC day, days with lines too young to check, {day: next timestamp at which a young line matures})."""
    branch = branch or _default_branch(root)
    since = f"--since={(now - dt.timedelta(days=days)).strftime('%Y-%m-%dT00:00Z')}"
    every = _git_text(root, "log", "--format=%ct %H", since, branch, "--")
    if every is None: return None, set(), None
    entries = [(int(ct), sha) for ct, sha in (ln.split() for ln in every.splitlines() if ln)]
    tips = sorted(reversed(entries), key=lambda x: x[0])
    times = [ct for ct, _ in tips]
    per, partial, added = {}, set(), []   # added: (day, "tip:path", line)
    next_check = {}
    proc = subprocess.Popen(["git", "-C", str(root), "log", "--full-history", "--no-merges", "-p", "-U0", "--no-color", "--no-ext-diff", "--format=\x01%H %ct", since, branch, "--", *GOOD_PATHSPEC], stdout=subprocess.PIPE)
    try:
        block, head, started = [], None, False
        def flush():
            nonlocal block, head, next_check
            if not started or head is None: block, head = [], None; return
            lines = block
            h = head.split()
            if len(h) < 2: block, head = [], None; return
            ct = int(h[1])
            day = dt.datetime.fromtimestamp(ct, UTC).strftime("%Y-%m-%d")
            per.setdefault(day, 0)
            if ct + 86400 > now.timestamp():
                partial.add(day)
                next_check[day] = min(next_check.get(day, ct + 86400), ct + 86400)
            else:
                tip = tips[bisect.bisect_right(times, ct + 86400) - 1][1]
                path, hunk, renamed = None, False, False
                for l in lines:
                    if l.startswith("diff --git "): path, hunk, renamed = None, False, False
                    elif l.startswith("rename from"): renamed = True
                    elif l.startswith("@@"): hunk = True
                    elif not hunk and not renamed and l.startswith("+++ b/"): path = l[6:].rstrip("\t") if _good_file(l[6:].rstrip("\t")) else None
                    elif hunk and path and l.startswith("+") and not l.startswith("+++") and l[1:].rstrip("\r"):
                        added.append((day, f"{tip}:{path}", l[1:].rstrip("\r")))
            block, head = [], None
        deadline = time.monotonic() + 60
        buf = b""
        fd = proc.stdout.fileno()
        while True:
            while b"\n" not in buf:
                if time.monotonic() > deadline: raise subprocess.TimeoutExpired("git log", 60)
                r, _, _ = select.select([fd], [], [], 0.5)
                if not r:
                    if proc.poll() is not None: break
                    continue
                chunk = os.read(fd, 1 << 16)
                if not chunk: break
                buf += chunk
            if b"\n" not in buf: break
            raw, buf = buf.split(b"\n", 1)
            l = raw.decode(errors="replace")
            if _HEAD_LINE.match(l):
                flush(); started = True; head = l
            elif started:
                block.append(l)
        flush()
        rc = proc.wait(timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill(); proc.wait(); return None, set(), None
    finally:
        if proc.poll() is None: proc.kill()
    if rc != 0: return None, set(), None
    present = _lines_of(root, sorted({spec for _, spec, _ in added}))
    if present is None: return None, set(), None
    for day, spec, content in added:
        if content in present.get(spec, ()): per[day] += 1
    return per, partial, next_check


def good_lines(root, now, days=8):
    """{UTC day: good source lines} added on the default branch's no-merge commits in the window and still present 24 h later;
    a day younger than 24 h cannot be checked yet and is left out. A fixed number of git calls, however long the history."""
    per, partial, _ = _good_lines_detail(root, now, days)
    return per, partial

def _lines_of(root, specs):
    """{"commit:path": set of its lines} through two cat-file batches, each distinct blob read once; None when git fails."""
    def batch(flag, names):
        from swarm.core.landing import state as landing_state
        r = landing_state.git_proc(root, "cat-file", flag, input="".join(n + "\n" for n in names).encode(), text=False, timeout=120, unavailable=subprocess.CompletedProcess(("cat-file", flag), 124, "", "git unavailable"))
        return r.stdout if r.returncode == 0 else None
    if not specs: return {}
    checked = batch("--batch-check", specs)
    if checked is None: return None
    oids = {spec: p[0] for spec, row in zip(specs, checked.decode(errors="replace").split("\n")) if len(p := row.split()) == 3 and p[1] == "blob"}
    wanted = sorted(set(oids.values()))
    data = batch("--batch", wanted)
    if data is None: return None
    blobs, at = {}, 0
    for oid in wanted:
        eol = data.index(b"\n", at)
        size = int(data[at:eol].split()[2])
        blobs[oid] = set(data[eol + 1:eol + 1 + size].decode(errors="replace").splitlines())
        at = eol + size + 2
    return {spec: blobs[oid] for spec, oid in oids.items()}

# ---- the known bottlenecks, measured now (swarm pulse); an unreadable figure is None ("?"), never zero
# key: (label, unit). Your own earlier figures and targets come from pulse.baselines and pulse.targets; a target is "at most" except the ones in BOTTLENECKS_MORE
BOTTLENECKS = {
    "repair_pct": ("fresh tokens spent on review and landing repair, 24 h", "%"),
    "tok_per_land": ("fresh tokens per landed job, 24 h", "k"),
    "worst_runs": ("most runs of one brief, 24 h", ""),
    "repeat_reviews": ("bundled review ranges already reviewed at the same tip, 24 h", "%"),
    "restacks": ("branches restacked, 24 h", ""),
    "unmerged": ("unmerged lane branches", ""),
    "runner_cpu": ("runner CPU since it started, share of a core", "%"),
    "duty_cpu": ("train, tick and land CPU, 24 h", " min"),
    "box_pct": ("jobs run off this host, 24 h", "%"),
    "fallback_pct": ("box jobs that fell back to this host, 24 h", "%"),
    "ok_pct": ("jobs that ended ok, 24 h", "%"),
    "land_6h": ("landings recorded within 6 h of the job's end, 24 h", "%"),
    "queue_to_land": ("queued to landing recorded, median, 24 h", " h"),
    "finished_to_land": ("finished to landing recorded, median, 24 h", " h"),
    "claude_per_land": ("Claude use of the swarm's own sessions per landed job, last full day, list price", " cents"),
    "telemetry_age": ("age of the newest job in telemetry", " min"),
    "quota_age": ("age of the quota report", " h"),
}
BOTTLENECKS_MORE = {"box_pct", "ok_pct", "land_6h"}
REPAIR_JOBS = r"^(rv|rb-|rbb-|res-|resb-|land-|prep-land|train-)"


def _sh(*a):
    try: return subprocess.run(a, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired): return ""


def cpu_seconds(text):
    """'1h 2min 3.5s' or '300ms' as systemd writes it, in seconds."""
    f = {"d": 86400, "h": 3600, "min": 60, "s": 1, "ms": .001, "us": 1e-6}
    return sum(float(n) * f[u] for n, u in re.findall(r"([\d.]+)(min|ms|us|d|h|s)\b", text))


def runner_cpu(now):
    unit = settings.get("ops.service_unit")
    kv = dict(l.split("=", 1) for l in _sh("systemctl", "--user", "show", unit, "--timestamp=unix", "-p", "CPUUsageNSec", "-p", "ActiveEnterTimestamp").splitlines() if "=" in l)
    try: up = now.timestamp() - float(kv["ActiveEnterTimestamp"].lstrip("@"))
    except (KeyError, ValueError): return None
    return 100 * int(kv["CPUUsageNSec"]) / 1e9 / up if up > 600 and kv.get("CPUUsageNSec", "").isdigit() else None


def duty_cpu():
    stem = settings.get("ops.service_unit").removesuffix(".service"); units = [f"{stem}-{d}.service" for d in ("land", "tick", "train")]
    rows = re.findall(r"Consumed (.+?) CPU time", _sh("journalctl", "--user", "--since", "-24h", "-o", "cat", *(x for u in units for x in ("-u", u))))
    return sum(map(cpu_seconds, rows)) / 60 if rows else None


def restacks(root, now):
    since, n, seen = now - dt.timedelta(hours=24), 0, False
    try: lines = (root / "OPS_LOOP.log").read_text(errors="replace").splitlines()
    except OSError: return None
    for l in lines:
        if not (m := re.match(r"(\d\d-\d\d \d\d:\d\d)Z\trestack\t.*?(\d+) rebased", l)): continue
        if month_day_time(m[1], now, future_slop=dt.timedelta(days=1)) >= since: n, seen = n + int(m[2]), True
    return n if seen else None


def worst_runs(rows):
    """Runs of the brief that ran most: a retry, a continuation or a requeue is the same brief."""
    return max(collections.Counter(re.sub(r"(-(cont|retry|rq|again)\d*)+$", "", r[0] or "") for r in rows).values(), default=None)


def repeat_reviews(root, now):
    seen, n = set(), 0
    for p in (root / "done").glob("rvb-*.md"):
        try:
            if now.timestamp() - p.stat().st_mtime > 86400: continue
            ranges = re.findall(r"(?m)^## \d+\. (\S+) \((\w+\.\.\w+)\)", p.read_text(errors="replace"))
        except OSError: continue
        n += len(ranges); seen.update(ranges)
    return 100 * (n - len(seen)) / n if n else None


def landing_times(con, now, since, name="swarm", until=None):
    """(landings merged within 6 h of the job's end %, median hours from queued to merged, median hours from finished to merged, Claude cents of the swarm's own sessions per landed job yesterday); None for what cannot be read.
    The swarm's own sessions are the Claude projects whose folder name holds the data folder's name, without the jobs in its work folder."""
    got = rows(con, "SELECT (julianday(l.ts)-julianday(j.ended))*24, (julianday(l.ts)-julianday(j.queued))*24 FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE l.ts>=? AND l.ts<? AND j.ended IS NOT NULL", (since, until or "9999"), default=[])
    day = (now - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    cost, landed = row(con, f"SELECT (SELECT sum(cost_usd) FROM claude_usage_proj WHERE day=? AND project LIKE ? AND project NOT LIKE ?), (SELECT count(*) FROM jobs WHERE landed=1 AND substr(ended,1,10)=?)", (day, f"%{name}%", f"%{name}-work-%", day), default=None) or (None, None)
    return (100 * sum(e <= 6 for e, _ in got) / len(got) if got else None, median(q for _, q in got), median(e for e, _ in got), 100 * cost / landed if cost and landed else None)


def _land_ts(t):
    """lands.ts ('2026-12-29T00:01Z') as epoch seconds, or None."""
    for fmt in ("%Y-%m-%dT%H:%MZ", "%Y-%m-%dT%H:%M:%SZ"):
        try: return dt.datetime.strptime(t, fmt).replace(tzinfo=UTC).timestamp()
        except (ValueError, TypeError): pass
    return None


def _git(repo, *a):
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(repo, *a, text=True, timeout=20, unavailable=subprocess.CompletedProcess(a, 124, "", "git unavailable"))
    return r.stdout.split()


def _resolve(repo, sha, cache=None):
    """A short review-named sha resolved to its full form when the repo is readable, else as named."""
    if not sha or len(sha) >= 40 or not repo: return sha
    key = (repo, sha)
    if cache is not None and key in cache: return cache[key]
    got = _git(repo, "rev-parse", "--verify", "-q", sha + "^{commit}")
    out = got[0] if got else sha
    if cache is not None: cache[key] = out
    return out


def _landed_head(repo, sha, cache=None, resolve_cache=None):
    """The commit(s) a landing put on main: the recorded sha itself and, for a two-parent merge, its branch-side parent."""
    key = (repo, sha)
    if cache is not None and key in cache: return set(cache[key])
    out = {_resolve(repo, sha, resolve_cache)} if sha else set()
    if repo and sha:
        ps = _git(repo, "rev-parse", "--verify", "-q", sha + "^2")
        if ps: out.add(ps[0])
    if cache is not None: cache[key] = frozenset(out)
    return out


def verdict_read_windows(root, con, now):
    """Per window (last 24 h, prior 24 h): (landings, verdict-read-before-merge count, rate %).

    A landing counts as verdict-read when the newest pre-merge review verdict of its job family (rv/rv2, ended
    ok) is land and its read commit is the exact landed head; a later drop or fix overrides an earlier land.
    Unreadable windows return None."""
    from swarm.core.landing import ready as _ready
    from swarm.core.paths import job_of
    root = pathlib.Path(root)
    out = {}
    out_names = _ready.listing(root / "out")
    states = _ready._log_states(root)   # one consistent snapshot for the whole read: the live ledger can append many times during it
    for label, lo, hi in (("24h", now - dt.timedelta(hours=24), now), ("prior", now - dt.timedelta(hours=48), now - dt.timedelta(hours=24))):
        try:
            rows = con.execute("SELECT brief_id, repo, merge_sha, ts FROM lands WHERE coalesce(outcome,'')='' AND ts>=? AND ts<?",
                               (iso(lo), iso(hi))).fetchall()
        except Exception: return None
        read = 0
        head_cache, resolve_cache = {}, {}
        for brief, repo, sha, ts in rows:
            at = _land_ts(ts)
            if at is None: continue
            heads = _landed_head(repo, sha, head_cache, resolve_cache)
            fam = job_of(root, brief)
            newest = None
            for prefix in ("rv", "rv2"):
                for n, job, _lane in _ready._verdict_logs(prefix, fam, root, names=out_names, states=states):
                    f = root / "out" / n
                    try:
                        if f.stat().st_mtime > at: continue
                        v = _ready.parse_verdict(_ready._log_text(f))
                    except OSError: continue
                    if not v: continue
                    cand = (os.stat(f).st_mtime_ns, v == "drop", v, _ready._reads(root, job))
                    if newest is None or cand[:2] > newest[:2]: newest = cand
            got = _resolve(repo, newest[3], resolve_cache) if newest and newest[2] == "land" and newest[3] else ""
            read += bool(got and got in heads)
        out[label] = (len(rows), read, 100.0 * read / len(rows) if rows else None)
    return out


def verdict_read_line(vr):
    """The verdict-read-before-merge line: count/rate for the last 24 h and the prior 24 h, or None when unreadable."""
    if not vr or vr.get("24h") is None: return None
    a, b = vr.get("24h"), vr.get("prior")
    cell = lambda w: "-" if w is None else f"{w[1]}/{w[0]} ({w[2]:.0f}%)" if w[2] is not None else f"{w[1]}/{w[0]}"
    return f"verdict read before merge: 24h {cell(a)} | prior 24h {cell(b)}"


def measure_bottlenecks(con, now, root, unmerged=None, quota_age=None, telemetry_age=None):
    since = iso_minute(now - dt.timedelta(hours=24))
    jobs = con.execute("SELECT job, coalesce(tok_in_fresh,0)+coalesce(tok_output,0), landed, where_run FROM jobs WHERE ended>=?", (since,)).fetchall()
    fresh, landed = sum(r[1] for r in jobs), sum(1 for r in jobs if r[2])
    repair = sum(r[1] for r in jobs if re.match(REPAIR_JOBS, r[0] or ""))
    off, host = sum(r[3] not in (None, "", "host", "local") for r in jobs), sum(r[3] == "host" for r in jobs)
    why = rows(con, "SELECT coalesce(s.host_reason,''), count(*) FROM jobs j JOIN job_settings s ON s.id=j.id WHERE j.ended>=? AND j.where_run='host' GROUP BY 1", (since,), default=None)
    fell = None if why is None else (dict(why).get("box fallback", 0) if dict(why).get("", 0) <= sum(dict(why).values()) / 10 else None)   # an older db has no column; most host jobs unrecorded: no guess
    land_6h, queue_to_land, finished_to_land, claude_per_land = landing_times(con, now, since, pathlib.Path(root).name)
    ok = scalar(con, "SELECT 100.0*avg(coalesce(success,ok)) FROM jobs WHERE ended>=? AND coalesce(success,ok) IS NOT NULL", (since,))
    return dict(ok_pct=ok, land_6h=land_6h, queue_to_land=queue_to_land, finished_to_land=finished_to_land, claude_per_land=claude_per_land, repair_pct=100 * repair / fresh if fresh else None, tok_per_land=fresh / landed / 1000 if landed else None,
                worst_runs=worst_runs(jobs), repeat_reviews=repeat_reviews(root, now), restacks=restacks(root, now), unmerged=unmerged, runner_cpu=runner_cpu(now), duty_cpu=duty_cpu(),
                box_pct=100 * off / (off + host) if off + host else None, fallback_pct=100 * fell / (off + fell) if fell is not None and off else None,
                telemetry_age=telemetry_age, quota_age=quota_age)


def bottleneck_lines(m):
    bases, goals = settings.get("pulse.baselines"), settings.get("pulse.targets")
    out = ["-- BOTTLENECKS (now" + " | baseline" * bool(bases) + " | target" * bool(goals) + ") --"]
    for k, (label, unit) in BOTTLENECKS.items():
        v, goal = m.get(k), goals.get(k); ok = goal is None or v is not None and (v >= goal if k in BOTTLENECKS_MORE else v <= goal)
        out.append(f"{'?  ' if v is None else 'ok ' if ok and goal is not None else '-> ' if not ok else '   '}{label}: {'?' if v is None else f'{v:.0f}{unit}'}"
                   + "".join(f" | {x.get(k, '-')}{unit if k in x else ''}" for x in (bases, goals) if x))
    return out


iso = iso_minute
def _pct(v): return "-" if v is None else f"{v:.0f}%"
def num_or_dash(v, nd=1): return "-" if v is None else f"{v:.{nd}f}"
tokm = fmt_tokens
def parse_costs(root):
    out = {}
    try: lines = (root / "provider_costs.tsv").read_text(errors="replace").splitlines()
    except OSError: return out
    for l in lines:
        p = l.split("\t")
        if len(p) >= 4 and not p[2].startswith("go_") and ((p[1], p[2]) not in out or p[0] >= out[(p[1], p[2])][0]):
            try: out[(p[1], p[2])] = (p[0], p[3] if p[2].endswith("resets_at") else float(p[3]))
            except ValueError: pass
    return out
def lane_quota_rec(root, cfg, lane, now):
    """One lane's reading-backed quota state (real windows only; no reading -> used None)."""
    try: return PULSE["routing"].lane_quota(cfg, lane, root, now.timestamp())
    except Exception: return dict(lane=lane, used=None, used_pct=None, windows=[], source="none", age_s=None, next_reset=None, held=False)
def parse_tunes(root, con):
    rows = []
    try: lines = (root / "POOL_TUNE.tsv").read_text(errors="replace").splitlines()
    except OSError: lines = []
    for l in (lines[1:] if lines and lines[0].startswith("ts\t") else lines):
        if len(p := l.split("\t")) >= 5 and p[2].lstrip("-").isdigit() and p[3].lstrip("-").isdigit(): rows.append(dict(ts=p[0], lane=p[1], old=int(p[2]), new=int(p[3]), reason=p[4]))
    seen = {(r["ts"], r["lane"]) for r in rows}
    try:
        for ts, lane, old, new, reason in con.execute("SELECT ts, lane, old, new, reason FROM tune ORDER BY ts"):
            if (ts, lane) not in seen: rows.append(dict(ts=ts, lane=lane, old=int(old), new=int(new), reason=reason))
    except sqlite3.Error: pass
    return sorted(rows, key=lambda r: r["ts"])
def agg(rs):
    real = [r for r in rs if r[1] != "restart"]; succ = [r for r in real if r[0]]
    tps = [r[2] for r in succ if r[2] is not None]; waits = [r[3] for r in real if r[3] is not None]; durs = [r[4] for r in succ if r[4] is not None]
    sp = 100.0 * len(succ) / len(real) if real else None; nc = sum(r[7] for r in real)
    return dict(jobs=len(rs), success_pct=sp, ok_pct=sp, nochange_pct=100.0 * nc / len(real) if real else None, med_tps=median(tps),
                avg_wait_min=sum(waits) / len(waits) / 60 if waits else None, avg_run_min=sum(durs) / len(durs) / 60 if durs else None)
def running_counts(root, now=None):
    """STATUS-backed running count by lane for the briefs currently in taken/."""
    root = pathlib.Path(root); ts = now.timestamp() if hasattr(now, "timestamp") else now
    return sr.running(sr.status_rows(root, 6, at=ts), [p.stem for p in (root / "taken").glob("*.md")])
def ready_rows(root):
    """The READY rows of LAND_READY as (repo, branch) pairs, read once for the count and the active holds."""
    try:
        return [(f[0], f[1]) for l in (pathlib.Path(root) / PULSE["ready_tsv"]).read_text(errors="replace").splitlines() if len(f := l.split("\t")) > 5 and f[5] == "READY"]
    except OSError: return []

def ready_count(root):
    """LAND_READY rows whose state column is READY."""
    return len(ready_rows(root))
_RESTART_CAUSES = {"restart", "restart_stopped", "stopped_requeued"}


def _sql_div(a, b):
    """SQLite numeric division for the integer/real mixes telemetry stores."""
    return int(a / b) if isinstance(a, int) and isinstance(b, int) else a / b


def _sql_round(v, nd):
    """SQLite round(): half away from zero, always a float."""
    if v is None: return None
    m = 10 ** nd
    return float(math.floor(v * m + 0.5) / m if v >= 0 else -math.floor(-v * m + 0.5) / m)


def _sql_median(vals):
    """The two-row median rule used by the v_provider/v_plan_use window SQL."""
    vals = sorted(vals)
    if not vals: return None
    n = len(vals)
    take = {(n + 1) // 2, (n + 2) // 2}
    got = [v for i, v in enumerate(vals, 1) if i in take]
    return sum(got) / len(got)


def _job_window_rows(con):
    """One 7-day jobs scan for the two compare tables (the window SQL used to scan it once per table)."""
    return con.execute("""SELECT provider_key, plan_name, model_key, lane, brief_type, attempt_no, fail_cause, success, ok,
        gen_s, speed_basis, gen_tokens, brief_id, landed, ended
        FROM jobs WHERE ended>=strftime('%Y-%m-%dT%H:%MZ','now','-7 days')""").fetchall()


def _compare_aggregates(rows):
    """Grouped provider and plan facts from the one scan, preserving the compare SQL's keys, counts and medians."""
    providers, plans = {}, {}
    for provider_key, plan_name, model_key, lane, brief_type, attempt_no, fail_cause, success, ok, gen_s, speed_basis, gen_tokens, brief_id, landed, ended in rows:
        provider, plan, model = ((x if x is not None else "unknown") for x in (provider_key, plan_name, model_key))
        bt = brief_type if brief_type is not None else ""
        key = (provider, plan, model, lane, bt)
        g = providers.setdefault(key, dict(attempts=0, n=0, succ=0, first_n=0, first_succ=0, toks=[]))
        g["attempts"] += 1
        sx = success if success is not None else ok
        real = (fail_cause or "") not in _RESTART_CAUSES
        if real and sx is not None:
            g["n"] += 1; g["succ"] += sx
            if attempt_no == 1: g["first_n"] += 1; g["first_succ"] += sx
        net = None
        if gen_s is not None and gen_s > 0 and speed_basis == "msg_net" and gen_tokens is not None:
            try: net = _sql_div(gen_tokens, gen_s)
            except (TypeError, ZeroDivisionError): pass
        if net is not None: g["toks"].append(net)
        pg = plans.setdefault((provider, plan), dict(n=0, succ=0, toks=[]))
        if real and sx is not None: pg["n"] += 1; pg["succ"] += sx
        if net is not None: pg["toks"].append(net)
    return providers, plans


def _provider_top_rows(con, top, rows=None):
    """The busiest 7-day v_provider rows, aggregated over one jobs scan (the view ranks every window and key)."""
    providers, _plans = _compare_aggregates(_job_window_rows(con) if rows is None else rows)
    rows = []
    for (provider, _plan, model, lane, bt), g in providers.items():
        med = _sql_median(g["toks"])
        rows.append((provider, model, lane, bt, g["n"],
                     _sql_round(100.0 * g["succ"] / g["n"], 1) if g["n"] else None,
                     _sql_round(100.0 * g["first_succ"] / g["first_n"], 1) if g["first_n"] else None,
                     _sql_round(med, 2) if med is not None else None, len(g["toks"]), g["attempts"]))
    rows.sort(key=lambda r: r[-1], reverse=True)
    return [r[:-1] for r in rows[:top]]


def _plan_use_rows(con, rows=None):
    """The v_plan_use rows from one jobs scan plus small lane_hist/meter reads; NULL means unknown as in the view."""
    rows7 = _job_window_rows(con) if rows is None else rows
    _providers, plan_success = _compare_aggregates(rows7)
    hist = con.execute("SELECT lane, ts, provider_key, billing, plan_usd, plan_period FROM lane_hist").fetchall()
    latest = {}
    for lane, ts, _pk, _billing, _usd, _period in hist:
        if ts and ts > latest.get(lane, ""): latest[lane] = ts
    plans, seen = [], set()
    for lane, ts, pk, billing, usd, period in hist:
        if ts != latest.get(lane) or billing != "plan" or not usd or usd <= 0: continue
        plan = f"{pk} ${float(usd):g}/{period or 'month'}"
        key = (pk, usd, period, plan)
        if key not in seen: seen.add(key); plans.append(dict(provider_key=pk, plan_usd=usd, plan_period=period, plan=plan))
    since24 = con.execute("SELECT strftime('%Y-%m-%dT%H:%MZ','now','-24 hours')").fetchone()[0]
    job_stats = {}
    for provider_key, plan_name, _model, _lane, _bt, _no, _fc, success, ok, _gs, _basis, _gt, brief_id, landed, ended in rows7:
        key = (provider_key, plan_name)
        x = job_stats.setdefault(key, dict(b24=set(), b7=set(), ok7=0, lands=0, has_lands=False))
        if brief_id is not None:
            x["b7"].add(brief_id)
            if ended is not None and ended >= since24: x["b24"].add(brief_id)
        if (success if success is not None else ok) == 1: x["ok7"] += 1
        if landed is not None: x["lands"] += landed; x["has_lands"] = True
    meter_lanes = collections.defaultdict(set)
    for lane, pk in con.execute("SELECT lane, provider_key FROM lane_hist WHERE billing='plan'"):
        meter_lanes[pk].add(lane)
    meter_rows = collections.defaultdict(list)
    for lane, window, used, ts in con.execute("SELECT lane, window, used_frac, ts FROM meter"):
        meter_rows[lane].append((window, used, ts or ""))
    def meter_for(pk, windows):
        best = None
        for lane in meter_lanes.get(pk, ()):
            for window, used, ts in meter_rows.get(lane, ()):
                if window in windows and (best is None or ts > best[1]): best = (used, ts)
        return _sql_round(100 * best[0], 1) if best and best[0] is not None else None
    def meter_note(pk):
        newest = max((ts for lane in meter_lanes.get(pk, ()) for _w, _u, ts in meter_rows.get(lane, ())), default="")
        if not newest: return "no meter"
        if newest < since24: return "stale >24h"
        return None
    out = []
    for p in sorted(plans, key=lambda x: x["plan_usd"]):
        j = job_stats.get((p["provider_key"], p["plan"]))
        ok7 = j["ok7"] if j else 0
        days = {"day": 1, "week": 7, "year": 365}.get(p["plan_period"], 30)
        fee = _sql_round((float(p["plan_usd"]) * 7.0 / days) / ok7, 4) if ok7 else None
        a = plan_success.get((p["provider_key"], p["plan"]))
        med = _sql_median(a["toks"]) if a else None
        out.append((p["plan"], len(j["b24"]) if j else 0, len(j["b7"]) if j else 0,
                    meter_for(p["provider_key"], ("monthly", "pass")), meter_for(p["provider_key"], ("weekly7d",)),
                    meter_for(p["provider_key"], ("window5h", "rolling5h", "session")), fee,
                    _sql_round(100.0 * a["succ"] / a["n"], 1) if a and a["n"] else None,
                    _sql_round(med, 2) if med is not None else None,
                    j["lands"] if j and j["has_lands"] else None, meter_note(p["provider_key"])))
    return out

def compare_lines(con, top=8):
    """Plans cheapest first (v_plan_use), then the busiest v_provider rows of the last 7 days; '-' is unknown, never zero."""
    f = lambda v: "-" if v is None else f"{v:g}" if isinstance(v, float) else str(v)
    try: rows7 = _job_window_rows(con)
    except Exception: rows7 = None
    try: plans = _plan_use_rows(con, rows7)
    except Exception:
        plans = con.execute("SELECT plan, briefs_24h, briefs_7d, used_month_pct, used_week_pct, used_short_pct, fee_per_success_usd, success_pct_7d, med_tok_s_7d, lands_7d, meter_note FROM v_plan_use").fetchall()
    try:
        rows = _provider_top_rows(con, top, rows7)
    except Exception:
        rows = con.execute("SELECT provider, model, lane, brief_type, n, success_pct, first_try_success_pct, med_tok_s, n_tok_s FROM v_provider WHERE win='7d' ORDER BY attempts DESC LIMIT ?", (top,)).fetchall()
    out = ["-- PLAN USE (cheapest first: briefs 24h/7d | used month/week/short % | fee per success | success % | tok/s | lands 7d) --"] if plans else []
    out += [f"{p}: {f(a)}/{f(b)} | {f(m)}/{f(w)}/{f(h)} | {f(fee)} | {f(ok)} | {f(tps)} | {f(land)}" + (f" ({note})" if note else "") for p, a, b, m, w, h, fee, ok, tps, land, note in plans]
    if rows: out.append("-- PROVIDERS 7d (success % (n) | first try % | tok/s (n)) --")
    out += [f"{pv}/{m} {lane} {bt}: {f(ok)} ({n}) | {f(first)} | {f(tps)} ({nt})" for pv, m, lane, bt, n, ok, first, tps, nt in rows]
    return out
def _box_state(cfg, provider):
    """Files under the swarm folder that say how many boxes of a provider are busy and alive (pulse.box_state)."""
    try: entries = settings.get("pulse.box_state", cfg) or {}
    except (Exception, SystemExit): entries = settings.SETTINGS["pulse.box_state"][0]
    return entries.get(provider) or {} if isinstance(entries, dict) else {}


def _box_spend_provider(cfg, costs):
    """First configured box provider with a spend or balance row, or a state entry, else None."""
    try: provs = list(settings.get("sandbox.provider", cfg) or [])
    except (Exception, SystemExit): provs = []
    try: state = settings.get("pulse.box_state", cfg) or {}
    except (Exception, SystemExit): state = settings.SETTINGS["pulse.box_state"][0]
    for p in provs:
        if p in state or (p, "spend_7d_usd") in costs or (p, "balance_usd") in costs: return p
    return next((p for p in state if any((p, k) in costs for k in ("spend_7d_usd", "balance_usd"))), None)


def _box_budget(cfg, provider):
    """Monthly box spend target in dollars: pulse.box_budget_usd, else the provider's spend_month_usd setting."""
    try: budget = float(settings.get("pulse.box_budget_usd", cfg) or 0)
    except (Exception, SystemExit): budget = 0
    key = f"{provider}.spend_month_usd"
    if not budget and key in settings.SETTINGS:
        try: budget = float(settings.get(key, cfg))
        except (Exception, SystemExit): budget = float(settings.SETTINGS[key][0])
    return budget


def offload_stats(con, root, cfg, now, cores=None, costs=None):
    """Box share against tick.offload_target_pct, the top host reasons, boxes and the offload triggers; reads only."""
    root = pathlib.Path(root); tk, S = cfg.get("tick", {}), cfg.get("schedule", {}); cores = cores or os.cpu_count() or 1; share = {}
    for key, h in (("h1", 1), ("h24", 24)):
        n = dict(con.execute("SELECT where_run, count(*) FROM jobs WHERE ended>=? AND where_run IS NOT NULL AND where_run NOT IN ('', 'local') GROUP BY 1", (iso(now - dt.timedelta(hours=h)),)))
        t = sum(n.values()); share[key] = dict(jobs=t, pct=100.0 * (t - n.get("host", 0)) / t if t else None)
    reasons = [list(r) for r in con.execute("SELECT coalesce(s.host_reason,'not recorded') why, count(*) n FROM jobs j LEFT JOIN job_settings s ON s.id=j.id WHERE j.ended>=? AND j.where_run='host' GROUP BY 1 ORDER BY n DESC, why LIMIT 3", (iso(now - dt.timedelta(hours=24)),))] if "host_reason" in columns(con, "job_settings") else None
    newest = parse_ts(con.execute("SELECT max(ended) FROM jobs").fetchone()[0]); costs = parse_costs(root) if costs is None else costs
    provider = _box_spend_provider(cfg, costs); state = _box_state(cfg, provider) if provider else {}
    try: busy = (root / state["busy"]).read_text(errors="replace").strip() or None if state.get("busy") else None
    except OSError: busy = None
    try: alive = len(json.loads((root / state["boxes"]).read_text(errors="replace"))) if state.get("boxes") else None
    except (OSError, ValueError, TypeError): alive = None
    spent, left = (costs.get((provider, k), (None, None))[1] for k in ("spend_7d_usd", "balance_usd")) if provider else (None, None)
    jobs, landed = con.execute("SELECT count(*), coalesce(sum(landed),0) FROM jobs WHERE ended>=? AND where_run='box'", (iso(now - dt.timedelta(days=7)),)).fetchone()
    box = dict(month=spent / 7 * 30, budget=_box_budget(cfg, provider), days=left / (spent / 7) if left is not None else None, job=spent / jobs if jobs else None, landed=spent / landed if landed else None) if spent else None
    ld = tk.get("offload_load")
    return dict(share=share, box=box, target=float(settings.get("tick.offload_target_pct", cfg)), reasons=reasons, busy=busy, alive=alive, age_min=(now - newest).total_seconds() / 60 if newest else None,
                offload_load=cores * float(tk.get("offload_load_frac", 0.5)) if ld is None else ld, offload_jobs=tk.get("offload_jobs", 5), host_jobs=int(S.get("host_jobs", max(1, cores // 2))))
def box_table(con, cfg, now, hours=24):
    """Per box provider and tool-owned box over the window: ok, landed, wall, cpu/mem where known, tps, setup failures, cost per job.
    A figure with no recorded source is None (shown as unknown), never zero."""
    since = iso(now - dt.timedelta(hours=hours)); lanes = cfg.get("lanes", {})
    lane_tools = {k: v.get("tool") for k, v in lanes.items() if isinstance(v, dict) and v.get("tool")}
    try:
        for lane, tool in con.execute("SELECT lane, tool FROM lane_hist WHERE tool IS NOT NULL ORDER BY ts"):
            lane_tools[lane] = tool
    except sqlite3.Error: pass
    try:
        calls = "tool_calls" if "tool_calls" in columns(con, "jobs") else "NULL"
        note = "usage_note" if "usage_note" in columns(con, "jobs") else "NULL"
        rs = con.execute(f"SELECT job, lane, box_provider, where_run, ok, landed, dur_s, mem_peak_kb, cpu_s, box_mem_peak_kb, box_cpu_s, tps, cost_usd, fail_cause, {calls}, {note} FROM jobs WHERE ended>=?", (since,)).fetchall()
    except Exception: return None
    setup = set()
    try:
        for job, lane in con.execute("SELECT job, lane FROM failures WHERE ts>=? AND (cause='sandbox_error' OR lower(coalesce(detail,'')) LIKE '%setup failed%' OR lower(coalesce(detail,'')) LIKE '%snapshot setup%' OR lower(coalesce(detail,'')) LIKE '%box setup%')", (since,)):
            setup.add((job, lane))
    except sqlite3.Error: pass
    loaded, _ = providers.load(settings.path("sandbox.provider_dir", cfg))
    names = sorted(set(loaded).union(settings.get("sandbox.provider", cfg)))
    for tool in sorted({t for t in lane_tools.values() if t}):
        own = _tools.of(tool).own_boxes({})
        if own and own not in names: names.append(own)
    out = {p: dict(provider=p, jobs=0, ok=0, landed=0, wall_min=None, cpu_s=None, mem_mb=None, tps=None, tool_calls=None, setup_fail=0, cost_per_job=None) for p in names}
    grp = {p: [] for p in out}
    for r in rs:
        job, lane, bp, wr, ok, landed, dur, mem, cpu, bmem, bcpu, tps, cost, fc, calls, note = r
        p = (bp or "").lower()
        if p not in grp:
            tool = lane_tools.get(lane) or ""
            L = lanes.get(lane) if isinstance(lanes.get(lane), dict) else {}
            own = _tools.of(tool).own_boxes(L) if tool else ""
            p = own if own in grp else None
        if p in grp: grp[p].append((job, lane, ok, landed, dur, mem, cpu, bmem, bcpu, tps, cost, fc, calls, re.search(r"estimated text only in=(\d+) out=(\d+)", note or "")))
    def med(vs):
        vs = sorted(v for v in vs if v is not None); n = len(vs)
        return (vs[n // 2] if n % 2 else (vs[n // 2 - 1] + vs[n // 2]) / 2) if n else None
    for p, items in grp.items():
        if not items: continue
        out[p].update(jobs=len(items), ok=sum(1 for x in items if x[2]), landed=sum(1 for x in items if x[3]),
                      wall_min=med([x[4] / 60.0 for x in items]), cpu_s=med([x[8] if x[8] is not None else x[6] for x in items]),
                      mem_mb=med([(x[7] if x[7] is not None else x[5]) / 1024.0 if (x[7] is not None or x[5] is not None) else None for x in items]),
                      tps=med([x[9] for x in items]), tool_calls=med([x[12] for x in items]),
                      setup_fail=sum(1 for x in items if (x[0], x[1]) in setup or "setup" in str(x[11] or "").lower() or x[11] == "sandbox_error"),
                      est_in=med([int(x[13][1]) if x[13] else None for x in items]), est_out=med([int(x[13][2]) if x[13] else None for x in items]),
                      cost_per_job=(sum(x[10] for x in items) / len(items) if all(x[10] is not None for x in items) else None))
    return out

def box_group_lines(con, win="24h"):
    """Grouped vs ungrouped box jobs over one window: jobs, covered jobs, setup s/brief, tokens per landed brief, box share and setup coverage."""
    try: rows = con.execute("SELECT grouping, jobs, covered_jobs, setup_s_per_brief, tokens_per_landed_brief, box_share_pct, coverage_pct FROM v_box_group WHERE win=?", (win,)).fetchall()
    except Exception: return ["box groups: view missing (old db)"]
    f2 = lambda v: "unknown" if v is None else f"{v:.1f}"
    out = [f"-- box groups {win}: grouping jobs covered setup_s/brief tok/landed share% cov% --"] + [f"{g:9}{j:>5} {c if c is not None else 0:>7} {f2(s):>12} {f2(t):>13} {sh if sh is None else round(sh,1):>6} {cv if cv is None else round(cv,1):>5}" for g, j, c, s, t, sh, cv in sorted(rows, key=lambda r: -r[1])]
    return out

def box_table_lines(bt, hours):
    fmt = lambda v, d=1: "unknown" if v is None else f"{v:.{d}f}"
    out = [f"-- box table ({hours:g}h: provider jobs ok landed wall_min cpu_s mem_mb tps tool_calls setup_fail $/job) --"]
    for p, r in bt.items():
        if not r.get("jobs"): continue
        calls = "" if r.get("tool_calls") is None else f"{r['tool_calls']:g}"
        cost = "unknown" if r.get("cost_per_job") is None else f"${r['cost_per_job']:.4f}"
        out.append(f"{p:9}{r.get('jobs', 0):>5}{r.get('ok', 0):>4}{r.get('landed', 0):>5} {fmt(r.get('wall_min')):>8} {fmt(r.get('cpu_s')):>8} {fmt(r.get('mem_mb'), 0):>8} {fmt(r.get('tps'), 0):>8} {calls:>10} {r.get('setup_fail', 0):>6} {cost:>10}")
        if r.get("est_in") is not None: out.append(f"{'':9}tokens not reported by {p}; its prompt and answer text alone: about {r['est_in']:.0f} in, {r['est_out']:.0f} out per job (median)")
    return out if len(out) > 1 else []

def unrecorded(con, root, now):
    """Jobs that ended over an hour ago, after the newest job row: telemetry runs each half hour, so any here means recording stopped."""
    newest = parse_ts(con.execute("SELECT max(ended) FROM jobs").fetchone()[0])
    if not newest: return 0
    return sum(1 for r in sr.status_rows(root, 24, at=now.timestamp()) if sr.report_outcome(r) in ("ok", "fail") and newest.timestamp() + 60 < sr.row_stamp(r)[0] < now.timestamp() - 3600)
def slot_stats(con, root, cfg, now):
    """Slots in use against schedule.total over the minutes in which at least one brief waited, 1 h and 24 h, with each lane's idle share;
    a running job counts from its start file. Idle slots beside waiting work are the balancing bottleneck."""
    root, total = pathlib.Path(root), int(cfg.get("schedule", {}).get("total", 0)); end = now.timestamp(); t0 = end - 86400
    rs = [(l, *(parse_ts(x).timestamp() if x else None for x in (q, s, e))) for l, q, s, e in con.execute("SELECT lane, queued, started, ended FROM jobs WHERE ended>=? AND started IS NOT NULL", (iso(now - dt.timedelta(hours=24)),))]
    for f in (root / "taken").glob("*.md"):
        try: rs.append((None, None, float((root / "live" / f"{f.stem}.start").read_text()), end))
        except (OSError, ValueError): pass
    for f in (root / "queue").glob("*.md"):
        try: rs.append(("", f.stat().st_mtime, end, end))
        except OSError: pass
    run, wait, per = [0] * 1441, [0] * 1441, {}; slot = lambda t: min(1440, max(0, int((t - t0) // 60)))
    for lane, q, s, e in rs:
        if q is not None and s > t0: wait[slot(q)] += 1; wait[slot(s)] -= 1
        if e > s: run[slot(s)] += 1; run[slot(e)] -= 1
        if lane and e > s: b = per.setdefault(lane, [0] * 1441); b[slot(s)] += 1; b[slot(e)] -= 1
    for a in (run, wait, *per.values()):
        for i in range(1, 1441): a[i] += a[i - 1]
    fill = [min(total, r + w) for r, w in zip(run, wait)]   # a slot no waiting brief could have filled is not a miss
    def avg(a, lo):
        m = [i for i in range(lo, 1440) if wait[i] > 0]
        return (sum(a[i] for i in m) / len(m), len(m)) if m else (None, 0)
    try: idle = json.loads((root / "live" / "idle_lanes.json").read_text())
    except (OSError, ValueError): idle = {}
    return dict(total=total, target=float(settings.get("pulse.targets", cfg).get("slot_pct", 0)), h1=avg(run, 1380), h24=avg(run, 0), idle=idle, fill=(avg(fill, 1380)[0], avg(fill, 0)[0]),
                lanes={l: (v.get("cap", 0), avg(per.get(l, [0] * 1441), 0)[0]) for l, v in cfg.get("lanes", {}).items() if v.get("cap")})
def landing_holds(root, cfg, now, ready=None):
    """Active landing holds with age, owner, reason, end and the READY branches each one keeps waiting."""
    now_ts = now.timestamp() if hasattr(now, "timestamp") else float(now)
    holds = _active_holds((cfg.get("landing") or {}).get("hold", []), now_ts)
    ap = getattr(PULSE["routing"], "active_path", None)
    try: mtime = ap().stat().st_mtime if callable(ap) else None
    except OSError: mtime = None
    ready = ready_rows(root) if ready is None else ready
    out = []
    for key, h in holds.items():
        rp, branch = key if isinstance(key, tuple) else (key, "")
        names = set(_branch_aliases(branch)) if branch else None
        behind = [b for r, b in ready if (os.path.basename(str(r).rstrip("/")) == os.path.basename(rp) or os.path.realpath(str(r)) == rp)
                  and (names is None or b in names)]
        since = h.get("since") or mtime
        out.append(dict(repo=os.path.basename(rp), owner=h["owner"], why=h["why"], until=h["until"], branch=branch,
                        age_h=(now_ts - since) / 3600 if since else None, branches=sorted(dict.fromkeys(behind))))
    return sorted(out, key=lambda x: (x["repo"], x["branch"]))


def routed_less(con, cfg, items, meters, lasts, tunes, pauses, tick, ostate, now):
    """Each lane that runs under its base cap, with the one reason that holds it there."""
    routing, T = PULSE["routing"], PULSE["telemetry"]
    def base_cap(lane, v):
        lo, hi = cfg.get("bounds", {}).get(lane, [0, v.get("cap", 0)]); cands = [v.get("base"), ostate.get("pool_base", {}).get(lane), v.get("cap") or None]
        cands += [t["old"] for t in reversed([t for t in tunes if t["lane"] == lane]) if (t["new"] == 0 and t["old"] > 0) or (t["old"] > t["new"] == v.get("cap"))]
        return max(lo, next((int(c) for c in cands if c), hi))
    routed = []
    for lane, v in items:
        cap, base = v.get("cap", 0), base_cap(lane, v); hv = routing.hold_until(pauses.get("holds", {}), lane, v); held = hv > now.timestamp(); mu = (meters.get(lane) or {}).get("used_pct"); last = lasts[lane]
        if not (held or cap < base or (mu is not None and mu >= 90)): continue
        if held: why = f"quota window hold until {dt.datetime.fromtimestamp(hv, UTC).strftime('%m-%d %H:%MZ')}"
        elif lane in tick.get("parked", {}): why = f"parked (tick.json cap {tick['parked'][lane]})"
        elif lane in ostate.get("provider_park", {}): why = "parked (provider park 30m)"
        elif v.get("fallback") and cap == 0: why = "fallback-zero" + (f": {last['reason']}" if last and "fallback" in last["reason"].lower() else "")
        elif (dwhy := T.degraded(con, lane, now)): why = "degraded: " + dwhy
        elif last and last["new"] == cap: why = f"tuner {last['old']}->{last['new']} ({last['reason']})"
        elif mu is not None and mu >= 90: why = f"quota window: meter {mu:.0f}% used"
        else: why = "cap below base (no tuner row)"
        routed.append(dict(lane=lane, cap=cap, base=base, reason=why))
    return routed


def landing_counts(root, cfg, now):
    """The train's own counts: ready, merged today, resolving, needing an owner, and the active holds."""
    try: train = json.loads((root / PULSE["train_json"]).read_text(errors="replace"))
    except (OSError, ValueError): train = {}
    train = train if isinstance(train, dict) else {}; mt, brs = train.get("merged_today", {}) or {}, train.get("branches", {}) or {}
    ready = ready_rows(root)
    landing = dict(ready=len(ready), merged_today=len(mt.get("branches", []) or []) if mt.get("date") == now.strftime("%Y-%m-%d") else 0,
                   resolving=sum(1 for x in brs.values() if isinstance(x, dict) and x.get("state") == "resolving"),
                   needs_owner=sum(1 for x in brs.values() if isinstance(x, dict) and str(x.get("state", "")).upper() == "NEEDS-OWNER"),
                   holds=landing_holds(root, cfg, now, ready=ready))
    return landing


def _target(x): return f", target {x['target']:g}%" if x["target"] else ""
def slot_line(s, now):
    def cell(a, of):
        if a[0] is None or not of: return "no work waited"
        pct_ = 100 * a[0] / of; return f"{a[0]:.1f}/{round(of, 1):g} ({pct_:.0f}%{' LOW' if pct_ < s['target'] else ''})"
    low = sorted(((c - a, l, a, c) for l, (c, a) in s["lanes"].items() if a is not None and c - a >= 0.5), reverse=True)[:5]
    why = ", ".join(f"{l} {v['why']} {max(0, now - v['since']) / 60:.0f}m" for l, v in s["idle"].items()) or "none"
    return (f"slots while work waits: 1h {cell(s['h1'], s['fill'][0])}, 24h {cell(s['h24'], s['fill'][1])}{_target(s)} | below share 24h: "
            + (", ".join(f"{l} {a:.1f}/{c}" for _, l, a, c in low) or "none") + f" | idle now: {why}")
def offload_line(o):
    def cell(s): return "no data" if s["pct"] is None else f"{s['pct']:.0f}%{' LOW' if s['pct'] < o['target'] else ''} ({s['jobs']}j)"
    why = "not recorded yet" if o["reasons"] is None else ", ".join(f"{k} {n}" for k, n in o["reasons"]) or "no data"
    stale = f"STALE: newest job {o['age_min']:.0f}m old | " if o["age_min"] is not None and o["age_min"] > 30 else ""
    boxes = f" | boxes busy {o['busy'] or '?'}, alive {'?' if o['alive'] is None else o['alive']}" if o["busy"] or o["alive"] is not None else ""
    b = o.get("box"); usd = lambda v, d: "?" if v is None else f"${v:.{d}f}"
    return (f"offload: {stale}box share 1h {cell(o['share']['h1'])}, 24h {cell(o['share']['h24'])}{_target(o)} | host 24h: {why}{boxes} | offload_load {o['offload_load']:g}, offload_jobs {o['offload_jobs']}, host_jobs {o['host_jobs']}"
            + (f"\nbox cost at the 7-day pace: {usd(b['month'], 0)} a month (target ${b['budget']:g}{', OVER' if b['month'] > b['budget'] else ''}), balance lasts {'?' if b['days'] is None else format(b['days'], '.0f')} days | {usd(b['job'], 4)} a job, {usd(b['landed'], 3)} a landed job" if b else ""))
def collect(root=None, cfg=None, now=None, hours=24, only=None, load=None, cores=None, dry=False):
    routing, T = PULSE["routing"], PULSE["telemetry"]; _proot = PULSE["ROOT"]
    root = pathlib.Path(root if root is not None else _proot); now = now or dt.datetime.now(UTC); cfg = cfg or routing.load(); LC = cfg.get("lanes", {}); old, T.ROOT = T.ROOT, root; con = T.open_ro(root=root)
    try:
        wN, w1 = iso(now - dt.timedelta(hours=hours)), iso(now - dt.timedelta(hours=1)); costs = parse_costs(root); meters = {lane: lane_quota_rec(root, cfg, lane, now) for lane in LC}; reads = routing.quota_readings(root, cfg, now.timestamp())
        rf, rr = quota_report_rows(root, now)
        if rf:
            ats = [r["read_at"] for r in rr if r.get("read_at")]; wh = dt.datetime.fromtimestamp(max(ats), UTC) if ats else None
            if wh is None:
                m = re.search(r"(\d{4}-\d{2}-\d{2})", rf.name + " " + rf.read_text(errors="replace")[:150]); wh = parse_day(m[1], now) if m else None
            rd = "-" if wh is None else (wh.strftime("%Y-%m-%d") if not (wh.hour or wh.minute) else wh.strftime("%Y-%m-%dT%H:%MZ")); ag = (now - wh).total_seconds() / 3600 if wh else None
            report = dict(file=rf.name, read=rd, when=wh, age_h=ag, stale=bool(ag and ag > 24), rows=rr)
        else: report = dict(file=None, read="-", when=None, age_h=None, stale=False, rows=[])
        plans = {lane: dict(usd=usd, period=period, source=source) for lane, usd, period, source in con.execute("SELECT lane, plan_usd, plan_period, source FROM lane_hist WHERE plan_usd IS NOT NULL ORDER BY ts, rowid")}
        q = collections.Counter()
        for fp in (root / "queue").glob("*.md"):
            try: q[(m := re.search(r"^lane:\s*(\S+)", fp.read_text(errors="replace"), re.M)) and m[1] or "any"] += 1
            except OSError: pass
        run = running_counts(root, now); lanes = {}; sx = T.success_sql(); items = [(k, v) for k, v in LC.items() if not only or k == only]
        for lane, v in items:
            rs = con.execute(f"SELECT {sx}, fail_cause, tps, wait_s, dur_s, ended, brief_type, {T.nochange_sql()} FROM jobs WHERE lane=? AND ended>=?", (lane, wN)).fetchall(); p = plans.get(lane, {})
            rec = dict(one_h=agg([r for r in rs if r[5] >= w1]), hours=agg(rs), cap=v.get("cap", 0), run=run.get(lane, 0), meter=meters.get(lane),
                       plan=dict(usd=p.get("usd"), period=p.get("period"), source=p.get("source")) if p else None, burn=T.burn_block(root, cfg, lane, now, reads.get(lane)), to=T.lane_times_outcome(con, lane, now))
            if bl := routing.boost_line(v, now.timestamp()): rec["boost"] = bl
            lanes[lane] = rec
        bts = {bt: dict(jobs=n, avg_wait_min=w, avg_run_min=r, total_min=tot) for bt, n, w, r, tot in con.execute(f"SELECT coalesce(nullif(brief_type,''),'build'), count(*), avg(wait_s)/60.0, avg(CASE WHEN {sx}=1 THEN dur_s END)/60.0, sum(CASE WHEN {sx}=1 THEN dur_s END)/60.0 FROM jobs WHERE ended>=? GROUP BY 1", (wN,)) if bt in ("build", "review", "scan", "plan")}
        tunes = parse_tunes(root, con); deg = []; lasts = {lane: (lt[-1] if (lt := [t for t in tunes if t["lane"] == lane]) else None) for lane in LC}
        for lane, v in items:
            if not (why := T.degraded(con, lane, now)): continue
            last = lasts[lane]; pool = v.get("pool"); peers = [p for p, x in LC.items() if p != lane and x.get("pool") == pool] if pool else []
            shifted = [f"{p} {x['old']}->{x['new']}" for p in peers if (pt := [t for t in tunes if t["lane"] == p and t["new"] > t["old"]]) for x in [pt[-1]]]
            if not shifted: shifted = [f"{p} (cap {LC[p].get('cap',0)})" for p in peers if LC[p].get("cap", 0) and con.execute("SELECT count(*) FROM jobs WHERE lane=? AND ended>=?", (p, w1)).fetchone()[0]]
            obs = con.execute("SELECT ts, running, cap, max_parallel_seen, n_429, n_quota_hold FROM lane_obs WHERE lane=? ORDER BY ts DESC LIMIT 1", (lane,)).fetchone()
            deg.append(dict(lane=lane, reason=why, tuner=dict(ts=last["ts"], old=last["old"], new=last["new"], reason=last["reason"]) if last else None,
                            obs=dict(zip(("ts", "running", "cap", "max_parallel", "n_429", "n_quota_hold"), obs)) if obs else None, shifted=shifted, pooled=bool(pool)))
        def jget(name):
            try: d = json.loads((root / name).read_text(errors="replace"))
            except FileNotFoundError: d = {}
            except (OSError, ValueError) as e:
                print(f"{name} corrupt ({e}); using {{}}", file=sys.stderr); d = {}
            return d if isinstance(d, dict) else {}
        pauses, tick, ostate = jget("pauses.json"), jget("tick.json"), {**jget("ops_state.json"), **jget("tune_state.json")}
        routed = routed_less(con, cfg, items, meters, lasts, tunes, pauses, tick, ostate, now)
        landing = landing_counts(root, cfg, now)
        try: landing["verdict_read"] = verdict_read_windows(root, con, now)
        except Exception: landing["verdict_read"] = None
        tidy = str(ostate.get("tidy", "")); gm = re.search(r"(\d+(?:\.\d+)?)\s*GB freed", tidy); failures = {}; noop_sub = collections.Counter()
        for cause, blame, sub, n in con.execute("SELECT cause, blame, sub_cause, count(*) FROM failures WHERE ts>=? AND (? IS NULL OR lane=?) GROUP BY cause, blame, sub_cause ORDER BY count(*) DESC, cause", (iso(now - dt.timedelta(hours=24)), only, only)):
            failures.setdefault(cause, {})[blame] = failures.setdefault(cause, {}).get(blame, 0) + n
            if cause == "noop" and sub: noop_sub[sub] += n
        value = []
        for lane in sorted(plans):
            if only and lane != only: continue
            p = plans.get(lane, {}); usd, period = p.get("usd"), p.get("period") or "month"; pd = PLAN_PERIOD_DAYS.get(period, 30)
            L = LC.get(lane, {}); row = quota_row(report["rows"], L); renewal = parse_day((row or {}).get("resets", ""), now) or plan_renewal(L, now, pd); start = now - dt.timedelta(days=pd)
            if renewal and now < renewal and renewal - dt.timedelta(days=pd) <= now: start = renewal - dt.timedelta(days=pd)
            roll = job_cost_rollup(con, lane, iso(start), success_expr=sx, unpriced=True)
            jobs, ok, landed, tokens, billed, mi, mo, nullc = (roll[k] for k in ("jobs", "ok", "landed", "tokens", "billed", "unpriced_in", "unpriced_out", "cost_null"))
            est = mi / 1e6 * float(L.get("price_in", 0)) + mo / 1e6 * float(L.get("price_out", 0)) if (L.get("price_in") or L.get("price_out")) else 0.0; m = meters.get(lane); qpct = m.get("used_pct") if m else None; days = (renewal - now).days if renewal and renewal > now else None
            burn = qpct / max(1.0, (now - start).total_seconds() / 86400) if qpct is not None else None
            plan_lane = bool(usd) and (L.get("billing") == "plan" or L.get("plan_usd") is not None)
            pc, share, basis = plan_cost(usd, pd, used=(qpct / 100 if qpct is not None else None), elapsed_days=(now - start).total_seconds() / 86400) if plan_lane else (None, None, None)
            total = pc if pc is not None else billed + est
            value.append(dict(lane=lane, flat=flat_lane(L), plan=(row or {}).get("plan") or p.get("source") or "-", jobs=jobs, ok=ok, landed=landed, success=ok, success_pct=100.0 * ok / jobs if jobs else None, ok_pct=100.0 * ok / jobs if jobs else None, tokens=tokens, billed=billed, estimated=est, cost_flagged=bool(est > 0 or (nullc or 0) > 0), cost=total, cost_basis=basis or "cash", plan_share=share, cost_per_ok=total / ok if ok else None, cost_per_success=total / ok if ok else None, cost_per_landed=total / landed if landed else None, plan_usd=usd, period=period, tokens_per_plan_dollar=tokens / usd if usd else None, jobs_per_plan_dollar=jobs / usd if usd else None, quota_pct=qpct, burn_per_day=burn, days_to_renewal=days, renewal=renewal.strftime("%Y-%m-%d") if renewal else None))
        box_provider = _box_spend_provider(cfg, costs); box_state = _box_state(cfg, box_provider) if box_provider else {}
        try: boxes = len(json.loads((root / box_state["boxes"]).read_text(errors="replace"))) if box_state.get("boxes") else 0
        except (OSError, ValueError, TypeError): boxes = 0
        box_balance = costs.get((box_provider, "balance_usd"), (None, None))[1] if box_provider else None
        study = study_lines(root, 7, now); t24 = T.lane_rows(con, now, 24); t1 = T.lane_rows(con, now, 1)
        if only: t24 = {k: v for k, v in t24.items() if k == only}; t1 = {k: v for k, v in t1.items() if k == only}
        table = {lane: dict(h24=t24.get(lane), h1=t1.get(lane), target=T.lane_target(cfg, lane)) for lane in sorted(set(t24) | set(t1))}
        model_table = T.model_provider_rows(con, now, hours=hours, lanes=LC); common_causes = T.common_causes_lines(T.failure_rows(con, now, hours=7 * 24, lanes=LC))
        cl, cltot = [], 0.0
        try:
            day = now.strftime("%Y-%m-%d"); rows = con.execute("SELECT project, sum(cost_usd), sum(messages), sum(tokens_out) FROM claude_usage_proj WHERE day=? GROUP BY project", (day,)).fetchall(); cltot = sum((r[1] or 0) for r in rows)
            sess = dict(con.execute("SELECT project, sessions FROM claude_usage_proj_sess WHERE day=?", (day,)).fetchall())
            for proj, cost, msgs, to in sorted(rows, key=lambda r: -(r[1] or 0))[:5]:
                omp = (to or 0) / max(1, msgs or 0)
                cl.append(dict(project=proj, cost=round(cost or 0, 6), share=(100.0 * (cost or 0) / cltot if cltot else None), sessions=sess.get(proj, 0), messages=msgs or 0, out_per_msg=omp))
        except Exception: cl = []
        try: weekly = weekly_trend(con, now, root)
        except Exception: weekly = None
        try: ratios = ratio_day_rows(con, root, now, cfg)
        except Exception: ratios = None
        return dict(weekly=weekly, ratios=ratios, undeployed=release.behind(root), unrecorded=unrecorded(con, root, now), slots=slot_stats(con, root, cfg, now), box_table=box_table(con, cfg, now, hours), box_group=box_group_lines(con), now_ts=now.timestamp(), offload=offload_stats(con, root, cfg, now, cores, costs=costs), now=now.strftime("%Y-%m-%d %H:%MZ"), hours=hours, queue=dict(sorted(q.items(), key=lambda kv: (-kv[1], kv[0]))), run=dict(run), cap={k: v.get("cap", 0) for k, v in LC.items()}, load=load if load is not None else os.getloadavg()[0], cores=cores or os.cpu_count() or 1, agent37_balance=box_balance, agent37_boxes=boxes, box_provider=box_provider, quota_report=dict(file=report["file"], read=report["read"], age_h=report["age_h"], stale=report["stale"]), lanes=lanes, brief_types=bts, degradation=deg, routed_less=routed, landing=landing, tidy=dict(gb_freed_today=float(gm[1]) if gm else None, line=tidy), failures=failures, noop_sub=dict(noop_sub), value=value, lane_table=table, model_table=model_table, common_causes=common_causes, study_lines=study, compare=compare_lines(con), claude_top5=cl, claude_total=cltot, claude_lane=any(v.get("tool") == "claude" for v in LC.values()), lane_backlog=(b := PULSE["archive_land"].backlog(root, R=cfg)), backlog_daily=(PULSE["archive_land"].backlog_daily(root, now=now.timestamp() if hasattr(now, "timestamp") else now, R=cfg, write=not dry, counts=(b or {}).get("by_repo")) if hasattr(PULSE["archive_land"], "backlog_daily") else {}), done_unlanded=done_unlanded(root, now, ostate.get("done_unlanded")))
    finally: con.close(); T.ROOT = old

def per_repo_line(daily):
    """The per-repo today|yesterday|change cells of the backlog line, biggest today first; zero-zero repos carry no signal."""
    rows = ((r, x) for r, x in daily.items() if x["today"] or x["yesterday"])
    return ", ".join(f"{r} {x['today']}|{'-' if x['yesterday'] is None else x['yesterday']}|{'-' if x['change'] is None else '%+d' % x['change']}" for r, x in sorted(rows, key=lambda kv: (-kv[1]['today'], kv[0])))

def _age_min(path, now):
    try: return max(0.0, (now.timestamp() - path.stat().st_mtime) / 60)
    except OSError: return None


def cpu_procs(limit=10):
    """Host-wide top CPU consumers grouped by process name: one pass over /proc, CPU seconds since boot."""
    clk = os.sysconf("SC_CLK_TCK")
    agg = {}
    try: pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError: return []
    for d in pids:
        try:
            with open(f"/proc/{d}/stat") as fh: line = fh.read()
            prefix, fields = line.rsplit(")", 1)
            name = prefix.split("(", 1)[1]
            f = fields.split()
            cpu = sum(map(int, f[11:13]))
        except (OSError, IndexError, ValueError): continue
        agg[name] = agg.get(name, 0) + cpu / clk
    return sorted(((round(c, 1), n) for n, c in agg.items()), reverse=True)[:limit]


def snapshot_lines(root=None, cfg=None, now=None):
    """The one status snapshot the ops tick writes every tick: queue, lanes, holds, landing backlog,
    telemetry age, top CPU processes by name and each input's age. Cheap reads only, no dashboard of its own."""
    from swarm.core import history as sr
    root = pathlib.Path(root if root is not None else PULSE.get("ROOT") or pathlib.Path(".")); now = now or dt.datetime.now(UTC)
    _r = PULSE.get("routing")
    cfg = cfg or (_r.load() if _r else {}); LC = cfg.get("lanes", {})
    out = []
    def o(x=""): out.append(x)
    snap = sr.snapshot(root, cfg, now.timestamp(), ready_rows=lambda *a, **k: [], train_line=lambda *a, **k: "",
                       git_text=lambda *a, **k: "", notify_load=lambda *a, **k: {})
    q = snap.get("queue") or {}
    o(f"queue: {q.get('total', '?')} queued" + ("" if not q.get("by_lane") else " (" + ", ".join(f"{k} {v}" for k, v in sorted(q["by_lane"].items(), key=lambda kv: -kv[1])) + ")"))
    lanes = snap.get("lanes") or {}
    o("lanes: " + (", ".join(f"{l} {v.get('run', 0)}/{v.get('cap', 0)} ok {v.get('ok_pct', '?')}%" for l, v in sorted(lanes.items())) or "none"))
    try:
        holds = landing_holds(root, cfg, now)
        o("holds: " + ("; ".join(f"{h['repo']}{' ' + h['branch'] if h['branch'] else ''} by {h['owner']}: {h['why']}" + (f" (age {h['age_h']:.1f}h)" if h.get('age_h') is not None else "") for h in holds) or "none"))
    except Exception as e: o(f"holds: unreadable ({e})")
    try:
        b = PULSE.get("archive_land").backlog(root, R=cfg)
        if b is None: o("landing backlog: no repo reads")
        else:
            by = b.get("by_repo") or {}
            o(f"landing backlog: {b.get('unmerged', '?')} unmerged, oldest {b.get('oldest_days', '?')}d, {b.get('superseded', '?')} superseded" + ("; top repos " + ", ".join(f"{r} {n}" for r, n in sorted(by.items(), key=lambda kv: -kv[1])[:5]) if by else ""))
    except Exception as e: o(f"landing backlog: unreadable ({e})")
    try:
        from swarm.core import telemetry as T
        con = T.open_ro(root=root)
        try:
            newest = con.execute("SELECT max(ended) FROM jobs").fetchone()[0]
        finally: con.close()
        age = (now - parse_ts(newest)).total_seconds() / 60 if newest else None
        stamp = root / ".telemetry_ingested"
        sa = _age_min(stamp, now)
        took = ""
        try: took = f", last ingest took {float(stamp.read_text().strip() or 0):.0f}s" if stamp.exists() else ""
        except (OSError, ValueError): pass
        o("telemetry age: " + ("newest job " + (f"{age:.0f} min old" if age is not None else "?") + ", ingest " + (f"{sa:.0f} min ago" if sa is not None else "never") + took if (age is not None or sa is not None) else "no telemetry yet"))
    except Exception as e: o(f"telemetry age: unreadable ({e})")
    procs = cpu_procs(10)
    o("top CPU processes by name: " + (", ".join(f"{n} {c:.0f}s" for c, n in procs) or "none"))
    from swarm.core import telemetry as T
    from swarm.core.landing import state as _lstate
    status_f, ready_f, tele_f = sr.status_file(root), root / (PULSE.get("ready_tsv") or _lstate.ready_path(root).name), T.db_path(root)
    route_f = pathlib.Path(getattr(_r, "PATH", "") or "")
    route = [(PULSE.get("routing_source") or "routing", route_f)] if _r and route_f != pathlib.Path(".") else []
    inputs = [(status_f.name, status_f), (ready_f.name, ready_f), (tele_f.name, tele_f),
              ("METERS.md", root / "METERS.md"), ("provider_costs.tsv", root / "provider_costs.tsv"),
              *route, ("PULSE.md", root / "PULSE.md")]
    try:
        rep = quota_report_rows(root, now)[0]
        if rep: inputs.append(("quota report " + rep.name, rep))
    except Exception as exc: logging.getLogger(__name__).debug("quota report rows failed: %s", type(exc).__name__)
    ages = ", ".join(f"{l} {a:.0f}m" for l, p in inputs if p and (a := _age_min(p, now)) is not None)
    o("input ages (min): " + (ages or "none readable"))
    o(f"snapshot {now.strftime('%Y-%m-%dT%H:%MZ')}")
    return out

def status_snap(st, *, env):
    """Write the one status snapshot file atomically every tick; swarm pulse prints it in under 2 s (--fresh keeps the live path)."""
    if env.DRY: return "dry: would write PULSE_SNAPSHOT.md"
    try:
        now = dt.datetime.now(dt.timezone.utc)
        with _read_cache():
            lines = snapshot_lines(root=env.ROOT, cfg=env.sw.load(), now=now)
        env.put("PULSE_SNAPSHOT.md", "\n".join(lines) + "\n")
    except Exception as e:
        return f"status snapshot failed: {e!r}"
    return ""


RATIO_CACHE_FILE = "PULSE_RATIO_GIT.json"


def _norm_path(path):
    return os.path.normpath(os.path.abspath(os.path.expanduser(str(path))))


def _under_path(path, base):
    try: return os.path.commonpath((path, base)) == base
    except (OSError, ValueError): return False


def _same_or_under(path, base):
    if not base: return False
    paths = {_norm_path(path), os.path.realpath(str(path))}
    bases = {_norm_path(base), os.path.realpath(str(base))}
    return any(_under_path(p, b) for p in paths for b in bases)


def _github_origin(url):
    u = (url or "").strip()
    return bool(re.match(r"(?i)^(?:https?|ssh|git)://(?:[^@/\s]+@)?github\.com(?::\d+)?/", u) or re.match(r"(?i)^[^@/\s]+@github\.com:", u))


def _ratio_url_key(url):
    """Remote URL repo identity without a userinfo/password copy: the cache must not duplicate credentials from .git/config."""
    u = (url or "").strip().lower().removesuffix(".git").rstrip("/")
    u = re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1", u)
    return re.sub(r"^[^/@\s]+@", "", u)


def _swarm_project_dir(root):
    common = (_git_text(root, "rev-parse", "--path-format=absolute", "--git-common-dir") or "").strip()
    if common:
        c = pathlib.Path(common)
        return _norm_path(c.parent if c.name == ".git" else c)
    return _norm_path(root)


def _ratio_config(cfg):
    repos = (cfg or {}).get("repos") or {}
    ws = str(repos.get("workspace") or "").strip()
    workspace = _norm_path(ws) if ws else ""
    local = set()
    def add(value):
        s = os.path.expanduser(str(value).strip()).rstrip("/")
        if not s: return
        if not os.path.isabs(s) and workspace: s = os.path.join(workspace, s)
        if os.path.isabs(s): local.add(os.path.realpath(s))
    for value in repos.get("extra_private") or []: add(value)
    for value in repos.get("private") or []: add(value)
    return workspace, local


def _ratio_keep(repo, swarmdir, cfg, origin):
    """True when one landed repo is a project repo for the ratio counts: the swarm itself, GitHub, or configured local workspace/extra repos."""
    posix = str(repo).replace(os.sep, "/")
    if "/mirror/" in posix or pathlib.Path(posix).name == "swarm-factory": return False
    norm = _norm_path(repo)
    if norm == swarmdir or os.path.realpath(norm) == os.path.realpath(swarmdir): return True
    if _github_origin(origin): return True
    workspace, local = _ratio_config(cfg)
    if workspace and _same_or_under(norm, workspace) and "/shared/" not in posix and "rivet-gg" not in posix: return True
    return any(_same_or_under(norm, base) for base in local)


def _ratio_repos(con, root, since, cfg):
    """[(repo checkout, cache/identity key)] for distinct landed .git dirs since the window start, deduped by remote URL and root commit."""
    try: rows = con.execute("SELECT repo, count(*) n FROM lands WHERE outcome IS NULL AND ts>=? AND repo LIKE '%.git' GROUP BY repo ORDER BY n DESC, repo", (since,)).fetchall()
    except sqlite3.Error: return []
    swarmdir = _swarm_project_dir(root)
    seen, out = set(), []
    for value, _n in rows:
        rp = pathlib.Path(str(value)).parent
        roots_text = _git_text(rp, "rev-list", "--max-parents=0", "HEAD")
        roots = roots_text.split() if roots_text else []
        if not roots or seen & set(roots): continue
        url = (_git_text(rp, "remote", "get-url", "origin") or "").strip()
        if not _ratio_keep(rp, swarmdir, cfg, url): continue
        key = _ratio_url_key(url) or str(rp)
        if key in seen: continue
        seen |= set(roots); seen.add(key)
        out.append((rp, key))
    return out


def _day_end_ts(day):
    return (dt.datetime.fromisoformat(day + "T00:00").replace(tzinfo=UTC) + dt.timedelta(days=1)).timestamp()


def _ratio_scan_days(now, needed):
    """Lookback passed to the git readers so their midnight-rounded --since covers the oldest needed day, no earlier."""
    dates = [dt.date.fromisoformat(d) for d in needed]
    return max(0, max((now.date() - d).days for d in dates))


def _newly_reachable_days(repo, old_head, head):
    """UTC committer days of commits (merges included: their trees can change line survival) that entered the default branch in old_head..head; None when git cannot say."""
    if not old_head or old_head == head: return set()
    text = _git_text(repo, "log", "--format=%ct", f"{old_head}..{head}")
    if text is None: return None
    out = set()
    for line in text.splitlines():
        try: out.add(dt.datetime.fromtimestamp(int(line), UTC).strftime("%Y-%m-%d"))
        except ValueError: return None
    return out


def _merged_entry_valid(ent, day, head, nowts, chain):
    if not isinstance(ent, dict): return False
    if ent.get("head") == head: return True
    return bool(chain and float(ent.get("at", 0) or 0) >= _day_end_ts(day))


def _good_entry_valid(ent, day, head, nowts, chain):
    if not isinstance(ent, dict): return False
    if chain and float(ent.get("at", 0) or 0) >= _day_end_ts(day) and not ent.get("partial"): return True
    if ent.get("head") != head: return False
    nxt = float(ent.get("next", 0) or 0)
    return not nxt or nowts < nxt


def _ratio_git_counts(root, repos, now, days7):
    """Aggregate _merged_lines/good_lines over repos, keeping immutable per-repo/day results in one small state file."""
    path = pathlib.Path(root) / RATIO_CACHE_FILE
    saved = _json_read(path, {})
    saved_repos = saved.get("repos") if isinstance(saved, dict) and isinstance(saved.get("repos"), dict) else {}
    nowts = now.timestamp()
    merged_all, good_all, partial_all = collections.Counter(), collections.Counter(), set()
    cache_repos = dict(saved_repos)
    for rp, key in repos:
        branch = _default_branch(rp)
        head = (_git_text(rp, "rev-parse", "--verify", branch) or "").splitlines()
        head = head[0].strip() if head else ""
        if not head: continue
        old = saved_repos.get(key) if isinstance(saved_repos.get(key), dict) else {}
        old_head = old.get("head") or ""
        chain = old.get("branch") == branch and old_head and (old_head == head or _git_text(rp, "merge-base", "--is-ancestor", old_head, head) is not None)
        merged = dict(old.get("merged") or {}) if chain else {}
        good = dict(old.get("good") or {}) if chain else {}
        if chain and old_head != head:
            new_days = _newly_reachable_days(rp, old_head, head)
            if new_days is None: merged, good = {}, {}
            else:
                for d in new_days:
                    merged.pop(d, None); good.pop(d, None)
                    good.pop((dt.date.fromisoformat(d) - dt.timedelta(days=1)).strftime("%Y-%m-%d"), None)
        need_m = [d for d in days7 if not _merged_entry_valid(merged.get(d), d, head, nowts, chain)]
        if need_m:
            scan_days = _ratio_scan_days(now, days7)   # git --since prunes at an older-dated parent: cover the whole window
            per = _merged_lines(rp, now, scan_days, branch, True)
            if per is not None:
                since_day = (now - dt.timedelta(days=scan_days)).strftime("%Y-%m-%d")
                for d in days7:
                    if d >= since_day:
                        merged[d] = {"n": (per.get(d) or [0])[0], "at": nowts, "head": head}
        need_g = [d for d in days7 if not _good_entry_valid(good.get(d), d, head, nowts, chain)]
        if need_g:
            scan_days = _ratio_scan_days(now, days7)   # same full window: a newer-dated commit can sit behind an older-dated parent
            per, part, next_by_day = _good_lines_detail(rp, now, scan_days, branch)
            if per is not None:
                since_day = (now - dt.timedelta(days=scan_days)).strftime("%Y-%m-%d")
                for d in days7:
                    if d >= since_day:
                        good[d] = {"n": per.get(d) or 0, "at": nowts, "head": head, "partial": d in part, "next": (next_by_day or {}).get(d, 0)}
        for d in days7:
            merged_all[d] += int((merged.get(d) or {}).get("n") or 0)
            g = good.get(d) or {}
            good_all[d] += int(g.get("n") or 0)
            if g.get("partial"): partial_all.add(d)
        cache_repos[key] = {"branch": branch, "head": head, "merged": merged, "good": good}
    if saved_repos != cache_repos:
        try: _json_write(path, {"version": 1, "repos": cache_repos})
        except OSError: pass
    return {d: merged_all[d] for d in days7}, {d: good_all[d] for d in days7}, partial_all

def ratio_day_rows(con, root, now, cfg=None):
    """ASKS 1220: per UTC day and trailing 7 days, tokens (cache reads included) per landed job, per commit and per good source
    line, for Claude (claude_usage, rebuilt) and for the swarm broken down by model (jobs ended that day). Commit and line counts
    cover the deduped project repos named by lands in the window; landed jobs cover every repo in lands."""
    days7 = [(now - dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    cutoff = days7[0] + "T00:00Z"
    repos = _ratio_repos(con, root, cutoff, cfg or {})
    commits, good, partial = _ratio_git_counts(root, repos, now, days7)
    goodd = {d: good.get(d) for d in days7}
    young_days = {d for d in days7 if (now - dt.datetime.fromisoformat(d + "T00:00").replace(tzinfo=UTC)).total_seconds() < 86400}
    for d in young_days:
        goodd[d] = None   # younger than 24 h: say so instead of a number
    landed = collections.defaultdict(lambda: collections.defaultdict(int))
    for day, m, n in con.execute("SELECT substr(l.ts,1,10), coalesce(j.model_key,j.model_res,j.model,'unknown'), count(*) FROM lands l LEFT JOIN jobs j ON j.id=l.job_row_id WHERE l.outcome IS NULL AND l.ts>=? GROUP BY 1,2", (cutoff,)):
        landed[day][m] += n
    toks = collections.defaultdict(lambda: collections.defaultdict(int))
    for day, m, t in con.execute("SELECT substr(j.ended,1,10), coalesce(j.model_key,j.model_res,j.model,'unknown'), sum(CASE WHEN j.tok_in_fresh IS NOT NULL THEN j.tok_in_fresh WHEN j.where_run IN ('box','agent37') AND coalesce(j.tok_cache_read,j.tok_cache_combined,0)>0 THEN max(0,coalesce(j.tokens_in,0)-coalesce(j.tok_cache_read,j.tok_cache_combined,0)) ELSE coalesce(j.tokens_in,0) END+(coalesce(j.tok_cache_read,j.tok_cache_combined,0)+coalesce(j.tok_cache_write,0))+CASE WHEN j.tok_output IS NOT NULL THEN j.tok_output+coalesce(j.tok_reasoning,0) ELSE coalesce(j.tokens_out,0) END) FROM jobs j WHERE j.ended>=? GROUP BY 1,2", (cutoff,)):
        toks[day][m] += t
    claude = collections.defaultdict(lambda: collections.defaultdict(int))
    try:
        for day, m, ti, to, cr, cw in con.execute("SELECT day, model, tokens_in, tokens_out, cache_read, cache_write FROM claude_usage WHERE day>=?", (days7[0],)):
            claude[day][m] += (ti or 0) + (to or 0) + (cr or 0) + (cw or 0)
    except sqlite3.Error:
        claude = collections.defaultdict(lambda: collections.defaultdict(int))
    def cell(v):
        return "-" if v is None else f"{v / 1000:.0f}k"
    rows = []
    all_landed = {d: sum(landed[d].values()) for d in days7}
    for day in days7:
        c = sum(claude[day].values())
        entries = [("claude:all", c)]
        models = sorted(set(toks[day]) | set(landed[day]))
        entries += [(f"swarm:{m}", toks[day][m]) for m in models if toks[day][m] or landed[day][m]]
        if not entries: continue
        lines = [f"-- day {day}" + (" (part day)" if day == now.strftime("%Y-%m-%d") else "") + " --"]
        young = day in young_days
        ld_all = all_landed[day]
        cm = commits.get(day) or 0
        gd = goodd.get(day)
        for label, tok in entries:
            src, m = label.split(":", 1)
            ld = ld_all if src == "claude" else landed[day].get(m, 0)
            gc = "-" if not gd else (cell(tok / gd) + ("~" if day in partial else ""))
            lines.append(f"  {label:26} landed {ld or '-'} tok/landed {cell(tok / ld) if ld else '-'} tok/commit {cell(tok / cm) if cm else '-'} tok/goodline {'young <24h' if young else gc}")
        rows.append("\n".join(lines))
    c7 = sum(sum(claude[d].values()) for d in days7)
    models7 = sorted({m for d in days7 for m in set(toks[d]) | set(landed[d])})
    l7all = sum(all_landed[d] for d in days7)
    cm7 = sum(commits[d] or 0 for d in days7)
    gdays = [d for d in days7 if goodd.get(d) is not None]
    g7 = sum(goodd[d] or 0 for d in gdays)
    young7 = bool(young_days & set(days7))
    out7 = ["-- trailing 7 days --", f"  claude:all                 landed {l7all or '-'} tok/landed {cell(c7 / l7all) if l7all else '-'} tok/commit {cell(c7 / cm7) if cm7 else '-'} tok/goodline {cell(c7 / g7) if g7 else '-'}{' excl-young' if young7 else ''}"]
    for m in models7:
        t7 = sum(toks[d].get(m, 0) for d in days7)
        l7 = sum(landed[d].get(m, 0) for d in days7)
        if not t7 and not l7: continue
        out7.append(f"  swarm:{m:26} landed {l7 or '-'} tok/landed {cell(t7 / l7) if l7 else '-'} tok/commit {cell(t7 / cm7) if cm7 else '-'} tok/goodline {cell(t7 / g7) if g7 else '-'}{' excl-young' if young7 else ''}")
    head = "-- tokens per landed job | commit | good line (cache reads included; Claude = rebuilt claude_usage, swarm by model; commits/good source lines: deduped default branches of project repos in the lands window (swarm, GitHub origins, configured workspace/local repos), landed jobs: all repos in lands) --"
    return [head] + rows + out7


def render(d):
    T = PULSE["telemetry"]; out = []; o = out.append
    bp = d.get("box_provider")
    o(f"swarm pulse {d['now']}  queue {sum(d['queue'].values())} ({', '.join(f'{k} {v}' for k, v in d['queue'].items()) or '0'})  run/cap {sum(d['run'].values())}/{sum(d['cap'].values())}  load {d['load']:.2f}/{d['cores']} cores" + (f"  {bp.title()} ${num_or_dash(d['agent37_balance'],2)} {d['agent37_boxes']} boxes" if bp and (d['agent37_balance'] is not None or d['agent37_boxes']) else ""))
    if d.get("undeployed"): o(f"NOT LIVE: main is {d['undeployed']} merges ahead of the running release; run swarm deploy, then plain swarm restart (no --now: it drains and coalesces)")
    if d.get("unrecorded"): o(f"NOT RECORDED: {d['unrecorded']} jobs ended over an hour ago and have no row in {T.db_path(T.ROOT).name}; the numbers below are stale")
    if d.get("slots"): o(slot_line(d["slots"], d["now_ts"]))
    if d.get("offload"): o(offload_line(d["offload"]))
    quota = d["quota_report"]; o("run/cap: " + ", ".join(f"{k} {d['run'].get(k,0)}/{v}" for k, v in d["cap"].items() if d["run"].get(k) or v) + f"  | quota report {quota['file'] or '-'} read {quota['read']}" + (f" age {quota['age_h']:.1f}h STALE>24h" if quota["stale"] else ""))
    o("-- lanes (1h | %gh) --" % d["hours"])
    for lane, x in d["lanes"].items():
        cs = [f"{s['jobs']}j success {_pct(s['success_pct'])} no-change% {_pct(s['nochange_pct'])} {num_or_dash(s['med_tps'],0)}t/s {num_or_dash(s['avg_wait_min'],1)}w/{num_or_dash(s['avg_run_min'],1)}r" for s in (x["one_h"], x["hours"])]
        m = x["meter"]; q = PULSE["routing"].quota_window_cell(m) if m else "-"; p = x["plan"]; pl = f"${p['usd']:g}/{p['period']}" if p and p.get("usd") else ("plan ?" if p else "-")
        o(f"{lane:11} {cs[0]} | {cs[1]} | q {q} | burn {x.get('burn','-')} | t {x.get('to','-')} | {pl}" + (f" | {x['boost']}" if x.get("boost") else ""))
    o("-- brief types (%gh) --" % d["hours"]); o("  ".join(f"{k}: {v['jobs']}j wait {num_or_dash(v['avg_wait_min'])}m run {num_or_dash(v['avg_run_min'])}m total {num_or_dash(v['total_min'],0)}m" for k, v in ((k, d["brief_types"].get(k, dict(jobs=0, avg_wait_min=None, avg_run_min=None, total_min=0))) for k in ("build", "review", "scan", "plan"))) or "none")
    jt = d.get("lane_table") or {}; keys = sorted(jt); classes = T.TOKEN_CLASSES
    for tag, key in (("24h", "h24"), ("1h", "h1")):
        out += [f"-- per-lane fails/tokens {tag} --", "lane        jobs  ok FAIL fail%  fail_cause split             st_rq    Mtok   MtokF ktok/ok ktok/land   q% tgt%"]
        for lane in keys:
            e = jt[lane]; r = e.get(key); t = e.get("target")
            if r is None: continue
            u = (d["lanes"].get(lane, {}).get("meter") or {}).get("used_pct"); q = "-" if u is None else f"{u:.0f}%"; tg = "-" if t is None else f"{t*100:.0f}%"
            kk = "-" if r["ktok_ok"] is None else f"{r['ktok_ok']:.1f}k"; kl = "-" if r["ktok_land"] is None else f"{r['ktok_land']:.1f}k"
            out.append(f"{lane:11}{r['jobs']:>5}{r['ok_n']:>4}{r['failed_n']:>5}{_pct(r['fail_pct']):>6}  {(r['causes'] or '-')[:28]:28}{r['stopped_rq']:>6}{r['tok_all']/1e6:>8.2f}{r['tok_failed']/1e6:>8.2f}{kk:>8} {kl:>9}{q:>5}{tg:>5}")
        out += [f"-- tokens per landed job {tag} (ktok/landed; noTok = share of jobs with no token data) --", "lane           build   rebase   review  noTok"]
        sums = {c: [0, 0] for c in classes}; aj = mj = 0
        for lane in keys:
            r = jt[lane].get(key)
            if r is None: continue
            aj += r["jobs"]; mj += r["notok_n"]; cells = [f"{lane:11}"]
            for c in classes:
                v = r[f"ktok_land_{c}"]; cells.append(("-" if v is None else f"{v:.1f}k").rjust(9))
                sums[c][0] += r[f"tok_landed_{c}"]; sums[c][1] += r[f"landed_{c}"]
            v = r["notok_pct"]; cells.append(("-" if v is None else f"{v:.0f}%").rjust(7))
            out.append("".join(cells))
        allc = "".join(("-" if not sums[c][1] else f"{sums[c][0] / sums[c][1] / 1000.0:.1f}k").rjust(9) for c in classes)
        out.append(f"{'ALL':11}" + allc + ("-" if not aj else f"{100.0 * mj / aj:.0f}%").rjust(7))
    out.append("-- by model x provider (%gh) --" % d["hours"])
    out.append("model                    provider        lineage                                               jobs success%  avg_min  p90_min   tok/s  $/success  comparison")
    for r in d.get("model_table") or []:
        cost = "-" if r["cost_per_success"] is None else f"${r['cost_per_success']:.3f}"
        out.append(f"{r['model'][:24]:24}{r['provider'][:15]:15}{r['lineage'][:52]:52}{r['jobs']:>5}{_pct(r['success_pct']):>8}{num_or_dash(r['avg_run_min']):>8}{num_or_dash(r['p90_run_min']):>8}{num_or_dash(r['med_tps'],0):>7}{cost:>10}  {r['comparison']}")
    if not d.get("model_table"): out.append("none")
    out.append("-- degradation -- rule: DEGRADED (1h success >=20pt under 24h min 5j / 1h tps <60% 24h / 2+ consecutive provider fails) -> rebalance gives it no more slots")
    for g in d["degradation"]:
        t, ob = g["tuner"], g["obs"]; ta = f"{t['ts']} {t['old']}->{t['new']} ({t['reason']})" if t else ("no tuner move (not a pool lane)" if not g["pooled"] else "no tuner move"); obs = f" obs {ob['ts']} run/cap {ob['running']}/{ob['cap']} max {ob['max_parallel']} 429={ob['n_429']} hold={ob['n_quota_hold']}" if ob else ""
        out.append(f"DEGRADED {g['lane']}: {g['reason']} | tuner: {ta} | shifted: {', '.join(g['shifted']) or 'none'}{obs}")
    if not d["degradation"]: out.append("none")
    out.append("-- why routed less --"); out.extend(f"{x['lane']}: cap {x['cap']}{' <' if x['cap'] < x['base'] else ' ='} base {x['base']} — {x['reason']}" for x in d["routed_less"])
    if not d["routed_less"]: out.append("none")
    L, t = d["landing"], d["tidy"]; out.append(f"-- landing/tidy -- READY {L['ready']} | train merged today {L['merged_today']} | resolving {L['resolving']} | NEEDS-OWNER {L['needs_owner']} || tidy: {num_or_dash(t['gb_freed_today'],2) if t['gb_freed_today'] is not None else '-'} GB freed today")
    if (line := verdict_read_line(L.get("verdict_read"))): out.append(line)
    for h in d.get("landing", {}).get("holds") or []:
        age = "age ?" if h["age_h"] is None else f"age {h['age_h']:.1f}h"
        until = dt.datetime.fromtimestamp(h["until"], UTC).strftime("%Y-%m-%d %H:%MZ") if h["until"] is not None else "until cleared"
        out.append(f"hold {h['repo']}" + (f" {h['branch']}" if h["branch"] else "") + f" by {h['owner']}: {h['why']} ({age}, {until}; branches: {', '.join(h['branches']) or 'none'})")
    if u := d.get("done_unlanded"): out.append(done_unlanded_line(u))
    if b := d.get("lane_backlog"):
        per = per_repo_line(d.get("backlog_daily") or {})
        out.append(f"lane branches: {b['unmerged']} unmerged, oldest {b['oldest_days']:g}d | {b['superseded']} superseded (archived not counted)" + (" | per repo: " + per if per else ""))
    byc = collections.Counter({c: sum(bl.values()) for c, bl in d["failures"].items()}); byb = collections.Counter({b: sum(bl.get(b, 0) for bl in d["failures"].values()) for b in {k for bl in d["failures"].values() for k in bl}})
    out.append(f"-- failures 24h ({sum(byc.values())}) -- by cause: " + (", ".join(f"{k} {v}" for k, v in byc.most_common()) or "none") + " | by blame: " + (", ".join(f"{k} {v}" for k, v in byb.most_common()) or "none"))
    if d.get("weekly"): out.extend(weekly_lines(d["weekly"]))
    if d.get("ratios"): out.extend(d["ratios"])
    if d.get("bottlenecks"): out.extend(bottleneck_lines(d["bottlenecks"]))
    if d.get("common_causes"): out += ["-- common causes 7d (short) --", *d["common_causes"]]
    if d.get("noop_sub"): out.append("-- noop sub-causes 24h -- " + ", ".join(f"{k} {v}" for k, v in sorted(d["noop_sub"].items())))
    out.append("-- VALUE (period per plan; ~ = cost estimated from prices) --")
    for v in d["value"]:
        cost = (f"${v['billed']:.2f}" + (f"+${v['estimated']:.2f}~" if v["estimated"] else "") + ("~" if v["cost_flagged"] and not v["estimated"] else "")) if v["cost_basis"] == "cash" else f"${v['cost']:.2f}({v['cost_basis']} {_pct((v['plan_share'] or 0) * 100)})"
        plan = f"${v['plan_usd']:g}/{v['period']}" if v["plan_usd"] else "plan?"
        burn = (f"{num_or_dash(v['burn_per_day'])}%/d vs {v['days_to_renewal']}d" if v["burn_per_day"] is not None and v["days_to_renewal"] is not None else f"{num_or_dash(v['burn_per_day'])}%/d" if v["burn_per_day"] is not None else "-")
        cs = "-" if v["cost_per_success"] is None else "$" + num_or_dash(v["cost_per_success"], 3); cl = "-" if v["cost_per_landed"] is None else "$" + num_or_dash(v["cost_per_landed"], 3)
        base = f"{v['lane']:11} {v['plan'][:14]:14} {v['jobs']}j landed {v['landed']} {tokm(v['tokens'])} {'success ' + _pct(v['success_pct']) if v['jobs'] else 'success -'} "
        if v["flat"]:
            out.append(base + f"within plan {plan if v['plan_usd'] else 'free'} q {_pct(v['quota_pct'])} $0 marginal cost {cost} $/success {cs} $/landed {cl} renew {v['renewal'] or '-'}")
        else:
            out.append(base + f"cost {cost} plan {plan} tok/$ {num_or_dash(v['tokens_per_plan_dollar'],0)} jobs/$ {num_or_dash(v['jobs_per_plan_dollar'],1)} $/success {cs} $/landed {cl} q {_pct(v['quota_pct'])} burn {burn} renew {v['renewal'] or '-'}")
    if d.get("box_table"): out.extend(box_table_lines(d["box_table"], d.get("hours", 24)))
    out.extend(d.get("box_group") or [])
    out.extend(d.get("study_lines") or []); out.extend(d.get("compare") or [])
    c5 = d.get("claude_top5") or []
    if c5 or d.get("claude_lane"):
        parts = []
        for p in c5:
            sh = "-" if p.get("share") is None else f"{p['share']:.0f}%"
            parts.append(f"{p['project']} {sh} ${p['cost']:.2f} {p.get('sessions', 0)}s")
        line = "Claude top 5 by project today: " + (", ".join(parts) if parts else "none")
        out.append(line)
    return "\n".join(out)


def main(argv=None):
    """swarm pulse: one-screen swarm picture from the telemetry store, METERS.md, provider_costs.tsv and the newest reports/QUOTA_CHROME_*.md."""
    p = argparse.ArgumentParser(prog="swarm pulse", description=main.__doc__); p.add_argument("--json", action="store_true"); p.add_argument("--lane"); p.add_argument("--hours", type=int, default=24)
    a = p.parse_args(argv)
    with _read_cache():
        d = collect(hours=max(1, a.hours), only=a.lane)
        if not a.lane:
            con = PULSE["telemetry"].open_ro()
            try: d["bottlenecks"] = measure_bottlenecks(con, dt.datetime.now(dt.timezone.utc), PULSE["ROOT"], unmerged=(d["lane_backlog"] or {}).get("unmerged"), quota_age=d["quota_report"]["age_h"], telemetry_age=d["offload"]["age_min"])
            finally: con.close()
    print(json.dumps(d, default=str, indent=1) if a.json else render(d))
