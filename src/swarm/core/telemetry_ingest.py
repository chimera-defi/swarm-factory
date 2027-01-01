"""Reading finished jobs into rows: STATUS events, opencode sessions and box logs, plus the token-usage study. telemetry.py's own names are read through `_T`; parsers, views and schema SQL are imported directly."""
import logging
import sqlite3
import collections, contextlib, datetime as dt, fcntl, json, math, os, pathlib, re, sqlite3, subprocess, sys, tempfile, threading
import time as _time

from swarm.core import brief as _brief
from swarm.core import causes
from swarm.core import config as _config
from swarm.core import history as _history
from swarm.core import settings as _settings
from swarm.core import telemetry_parse as _tp
from swarm.core import telemetry_views as _tv
from swarm.core import tools as _tools
from swarm.core.paths import CHAIN
from swarm.core.telemetry_schema import _Median, migrate

_T = None   # telemetry.py's globals, set once when it loads
_lock_local = threading.local()

@contextlib.contextmanager
def ingest_lock(root=None):
    """One telemetry ingest pass at a time. Reentrant inside the pass that already holds the flock; False means another pass is busy."""
    depth = getattr(_lock_local, "depth", 0)
    if depth:
        _lock_local.depth = depth + 1
        try: yield True
        finally: _lock_local.depth = depth
        return
    from swarm.core.landing import state as landing_state
    try:
        probe = open(pathlib.Path(root or _T["ROOT"]) / LOCK, "a"); probe.close()
    except OSError:
        lock = None
    else:
        lock = landing_state.try_lock(pathlib.Path(root or _T["ROOT"]) / LOCK, wait=False)
        if lock is None:
            yield False
            return
    _lock_local.depth = 1
    try: yield True
    finally:
        _lock_local.depth = 0
        if lock is not None:
            try: fcntl.flock(lock, fcntl.LOCK_UN)
            finally: lock.close()

BRANCHES_RE = re.compile(r"\bbranches=[1-9]")   # a box job that only moved lane branches did work
APPLIED_RE = re.compile(r"\bapplied live\b")   # a host job with no branch landed its change in place
READONLY_RE = re.compile(r"\bno branch, read-only\b")   # a no-worktree read-only/scan/plan/review job changed nothing

def _verdict(detail, log, patch=""):   # review/scan success: a written verdict, in the row, the log or the committed report patch
    return bool((detail or "").startswith("verdict=") or _T["has_verdict"](detail) or _T["has_verdict"](log) or _T["has_verdict"](patch))

def _changed(detail):   # a build that really changed something: a commit, a moved branch or an applied-live patch
    m = _T["COMMITS_RE"].search(detail or "")
    return bool((m and int(m.group(1)) > 0) or BRANCHES_RE.search(detail or "") or APPLIED_RE.search(detail or "") or READONLY_RE.search(detail or ""))

def success_of(kind, btype, ok, detail="", text="", log="", report=False, expected=False, patch=""):
    """Build success = a real change (commit, moved branch, applied live, report present); review/scan = written verdict, or a scan's named report; no-change counts only when the report is there or no change was the expected answer."""
    if not ok: return False
    detail = detail or ""
    if kind == "rv": return _verdict(detail, log, patch)
    if btype in ("review", "scan"): return _verdict(detail, log, patch) or (btype == "scan" and report) or _changed(detail) or (kind != "rv" and detail.startswith("no-change") and expected)
    if detail.startswith("no-change"): return report or expected
    return (_changed(detail) or report or not detail) if btype == "build" else True   # legacy ok rows with no detail stand

def miss_cause(kind, btype, detail="", log=""):
    """Cause of an ok row with success=0: wrong_model, missing_verdict, missing_report or no_change; None when it was a success."""
    detail, low = detail or "", (log or "").lower()
    if re.search(r"\bwrong model\b", low): return "wrong_model"
    if kind == "rv" or btype == "review": return "missing_verdict"
    if btype in ("scan", "plan"): return "missing_report"
    if detail.startswith("no-change") or re.match(r"\s*commits=\?", detail): return "no_change"
    return "no_change"

def _noop_ok(job, text="", ltext="", expect_noop=True):
    """True when a no-change/noop outcome is expected for this job (maintenance kind, report-only brief, completed rulings, or work already present)."""
    base, R = _tp._base(job or ""), _T["routing"]
    return (expect_noop and R.noop_expected(base)) or R.report_only(job or "", text) or R.verdict_answer(text, ltext) or R.output_answer(text, ltext) or bool(_T["report_name"](text)) or R.rulings_done(base, text, ltext) or R.no_change_answer(ltext, base, text) or R.allow_nochange_answered(text, ltext)

_SETTINGS_COLS = ("base_sha", "head_sha", "git_repo", "mem_peak_kb", "cpu_s", "group_id", "setup_s", "routing_version", "prompt_version", "first_edit_ts", "tests_started", "tests_ended")
_CAUSE_RULES = (
    (r"^fail.priv-report-in-diff", "priv_report_in_diff"),
    (r"key.{0,12}(in|found).{0,8}diff|secret.{0,12}diff|leaked key", "key_in_diff"),
    (causes.RATE_LIMIT.pattern, "rate_limit"),
    (r"quota|insufficient|(?s:credit.*exhaust|exhaust.*credit)|credit balance is too low|out of credits|credit[_ ]depleted|balance is empty", "quota"),
    (r"timed out|(?:gateway|request|connection|connect|read|idle|stream|upstream)[ _-]?timeout|timeout(?:error| exceeded| after)", "timeout"),   # a bare word may be the command's own `timeout 3600`
    (r"\b5\d\d\b|overload|provider|model_call|econn|unavailable|api error", "provider_error"),
    (r"no such file|errno 2|not a git|no-repo", "tool_error"),
)

def _epoch(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)

def _model_of(det, L):
    m = re.search(r"model=(\S+)", det or "")
    return m[1] if m else (L or {}).get("model", "")

def _ruling_log(root, job, lane, base=None, fallback="", filename=None):
    return _log_text(root, job, lane, filename) if (base or _tp._base(job)).startswith(("residue-", "rnl-")) else fallback

def _valid_wait(st, q):
    if not q: return None
    w = (st - q).total_seconds()
    return max(w, 0) if -120 <= w < 7 * 86400 else None   # start is rounded down to the minute, q is not: a job taken at once looks a little early

def _read_status():
    try: return _history.status_file(_T["ROOT"]).read_text()
    except OSError: return ""

_CLAUDE_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS file (path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, ino INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS record (path TEXT NOT NULL, line_no INTEGER NOT NULL, dedup TEXT NOT NULL, day TEXT, model TEXT, ts REAL,
  input_tokens INTEGER, output_tokens INTEGER, cache_read INTEGER, cache_write INTEGER, explicit_cost REAL,
  cwd TEXT, project TEXT, session TEXT, message TEXT, PRIMARY KEY (path, line_no));
"""
_CLAUDE_RECORD_COLS = ("path", "line_no", "dedup", "day", "model", "ts", "input_tokens", "output_tokens", "cache_read", "cache_write", "explicit_cost", "cwd", "project", "session", "message")


def _claude_records_cached(root, max_age_d=None, keys=None):
    """_claude_records for the ingest root, re-parsing only transcript files whose mtime/size/inode changed.

    The cache is derived data in the swarm root: token fields are stored raw and prices are applied when records are read,
    so a price-table edit does not invalidate unchanged transcripts. A missing or unreadable cache falls back to the direct scan.
    """
    root = pathlib.Path(root)
    pdir = _tp._claude_projects()
    if not pdir or not pathlib.Path(pdir).is_dir(): return []
    pp = pathlib.Path(pdir); scan_rates = {}
    files = list(_tp._claude_files(pp, max_age_d))
    keys = [keys] if isinstance(keys, str) else (keys or []); keys = [str(k).lower() for k in keys if k]
    try:
        cache = sqlite3.connect(root / ".claude_records_cache.db")
        try:
            cache.executescript(_CLAUDE_CACHE_SCHEMA)
            known = {p: tuple(v) for p, *v in cache.execute("SELECT path, mtime_ns, size, ino FROM file")}
            for f, st in files:
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                if known.get(str(f)) == sig: continue
                entries = _tp._claude_file_records(f, pp, st, scan_rates)
                cache.execute("DELETE FROM record WHERE path=?", (str(f),))
                cache.executemany(f"INSERT INTO record ({', '.join(_CLAUDE_RECORD_COLS)}) VALUES ({','.join('?' * len(_CLAUDE_RECORD_COLS))})",
                    [(str(f), line, json.dumps(key, separators=(",", ":")), r["day"], r["model"], r["ts"], r["input_tokens"], r["output_tokens"],
                      r["cache_read"], r["cache_write"], explicit, r["cwd"], r["project"], r["session"], r["message"])
                     for key, line, r, explicit in entries])
                cache.execute("INSERT OR REPLACE INTO file (path, mtime_ns, size, ino) VALUES (?,?,?,?)", (str(f), *sig))
            old = dt.datetime.now(dt.timezone.utc).timestamp() - 30 * 86400
            gone = [p for p in known if not pathlib.Path(p).exists()]
            for p in gone:
                cache.execute("DELETE FROM file WHERE path=?", (p,)); cache.execute("DELETE FROM record WHERE path=?", (p,))
            cache.execute("DELETE FROM record WHERE path IN (SELECT path FROM file WHERE mtime_ns<?)", (int(old * 1e9),))
            cache.execute("DELETE FROM file WHERE mtime_ns<?", (int(old * 1e9),))
            wanted = [str(f) for f, _st in files if not keys or any(k in str(f).lower() for k in keys)]
            rows = []
            for i in range(0, len(wanted), 500):
                part = wanted[i:i + 500]
                if part: rows += cache.execute(f"SELECT {', '.join(_CLAUDE_RECORD_COLS)} FROM record WHERE path IN ({','.join('?' * len(part))}) ORDER BY path, line_no", part).fetchall()
            cache.commit()
        finally:
            cache.close()
    except (OSError, sqlite3.Error):
        return _tp._claude_records(max_age_d=max_age_d, keys=keys)
    by_path = collections.defaultdict(list)
    for row in rows: by_path[row[0]].append(row)
    out, seen, rates = [], set(), {}
    for path in wanted:
        for _p, _line, dedup, day, model, ts, tin, tout, cr, cw, explicit, cwd, project, session, message in by_path.get(path, []):
            if dedup in seen: continue
            seen.add(dedup)
            out.append(dict(day=day, model=model, ts=ts, input_tokens=tin, output_tokens=tout, cache_read=cr, cache_write=cw,
                            cost_usd=_tp._claude_cost(model, tin, tout, cw, cr, explicit or 0.0, rates), cwd=cwd, path=path,
                            project=project, session=session, message=message))
    return out


def _claude_days(now, n):
    """The last n UTC day dates, today first."""
    return {(now - dt.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n)}


def _merge_claude_noshrink(con, table, keys, cols, rows):
    """INSERT OR REPLACE per row, but a later partial scan never shrinks a day: a column keeps its old value unless the new scan holds more."""
    ks, vs = list(keys), [c for c in cols if c not in keys]
    where = " AND ".join(f"{c}=?" for c in ks)
    sel = ",".join(vs)
    for r in rows:
        k = tuple(r[c] for c in ks)
        old = con.execute(f"SELECT {sel} FROM {table} WHERE {where}", k).fetchone() if where else None
        vals = [r[c] for c in vs]
        if old is not None:
            vals = [v if (o is None or (v is not None and v > o)) else o for v, o in zip(vals, old)]
        con.execute(f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", (*k, *vals))


def _tlog(ts, lane, job, msg):
    try:
        with open(_T["ROOT"] / "TELEMETRY.log", "a") as fh: fh.write(f"{_tp.iso(ts)}\t{lane}\t{job}\t{msg}\n")
    except OSError: pass

def _match_sessions(sess, job, lane, st, en, claimed=None, nxt=None):
    """Sessions of one attempt: by its work/<job> directory, else by the folder the runner recorded (a job that ran in its own cwd)."""
    lo, hi, found = st.timestamp() - 120, en.timestamp() + 300, sess.get(job)
    if not found and (rec := _tp.settings_of(job, lane, st, root=_T["ROOT"]) or {}).get("cwd"): lo, hi, found = rec["started"] - 5, rec["ended"], sess.get(rec["cwd"])
    return [s for s in found or [] if lo <= s[1] <= hi and (nxt is None or s[1] < nxt.timestamp())   # later sessions are the next attempt's
            and (claimed is None or s[0] not in claimed)]

def _collect_sources(job, lane, st, en, mm, db, since, claimed, require_line=False):
    sv = session_vals(mm, db, since)
    if mm: claimed.update(s[0] for s in mm)
    d, btps, bv = _box_sources(job, lane, st, en, require_line=require_line)
    rec, rv = _settings_vals(job, lane, st, en)
    return sv, d, btps, bv, rec, rv

def status_success(row, root=None):
    """Shared success definition on a STATUS row (work build vs review)."""
    if len(row) < 4: return False
    lane, job, ev = row[1], row[2], row[3]
    if ev == "reviewed": return True
    if ev != "ok": return False
    det, log = row[4] if len(row) > 4 else "", _log_text(root, job, lane, row[6] if len(row) > 6 else None)
    kind, text = ("rv" if job.startswith("rv") else "work"), _T["brief_text_at"](root, job)
    btype = _T["brief_type"](job, text) if text else ("review" if kind == "rv" else "build")
    if kind != "rv" and btype not in ("build", "review", "scan"): return True
    rep = bool(_T["report_name"](text) and report_present(root, job, text))
    patch = _report_patch_text(root, job) if (kind == "rv" or btype in ("review", "scan")) else ""
    return success_of(kind, btype, True, det, text, log, rep, (nochange_accepted(root, job, lane) or _noop_ok(job, text, log)) if btype == "build" or (kind != "rv" and btype in ("review", "scan") and det.startswith("no-change")) else False, patch)

def nochange_accepted(root, job, lane):
    """True when the runner itself took this run's no-change as the answer (worker._finish stamps the run's settings file)."""
    try: return json.loads((pathlib.Path(root or _T["ROOT"]) / "out" / f"{job}.{lane}.json").read_text()).get("nochange_ok") == 1
    except (OSError, ValueError, AttributeError): return False

def status_nochange(row, root=None):
    """True for an ok/noop build row that changed nothing (its own no-change% column)."""
    if len(row) < 4 or row[2] == "-": return False
    job, ev, det = row[2], row[3], row[4] if len(row) > 4 else ""
    if job.startswith("rv") or ev not in ("ok", "noop", "no_work"): return False
    text = _T["brief_text_at"](root, job)
    lg = _tp.oc2_plain(_T["routing"].tail_bytes(pathlib.Path(root or _T["ROOT"]) / "out" / f"{job}.{row[1]}.log", 6000))
    ltext = _ruling_log(root, job, row[1], fallback=lg, filename=row[6] if len(row) > 6 else None)   # rulings may sit only in the log
    if ev == "ok" and nochange_accepted(root, job, row[1]): return False
    if _noop_ok(job, text, ltext) or (text and _T["brief_type"](job, text) != "build"): return False
    return ev in ("noop", "no_work") or det.startswith("no-change")

def _backfill_success(con):
    """Populate jobs.success once on an older db from STATUS rows (build: commit/report; review: VERDICT line)."""
    root = _T["ROOT"]
    smap = {(r[2], r[1]): r for l in _read_status().splitlines() if len(r := l.split("\t")) > 3 and r[2] != "-"}
    for sid, job, lane, kind, btype, ok, fc in con.execute("SELECT id, job, lane, kind, brief_type, ok, fail_cause FROM jobs").fetchall():
        row = smap.get((job, lane))
        if not ok: succ = 0
        elif row is not None:
            succ = int(status_success(row, root) and not (btype == "build" and status_nochange(row, root)))
        elif kind == "rv" or btype in ("review", "scan"):
            succ = int(_T["has_verdict"](_log_text(root, job, lane)) or _T["has_verdict"](_report_patch_text(root, job)))
        else: succ = int(not (btype == "build" and fc == "noop"))
        con.execute("UPDATE jobs SET success=? WHERE id=?", (succ, sid))

_TOKEN_ONLY_EVENTS = ("held", "requeued", "outage")


def _terminals(ev):
    """(job, lane, own, start, t, e, det, dur, seen, next) per terminal STATUS event; own=True if it had its own start row; next is when the same job started again, else None; other rows are seen evidence (shared by ingest and backfill)."""
    start, seen, later, nxts = {}, {}, {}, []
    ev = list(ev)
    for t, _lane, job, e, _det, _dur in reversed(ev):
        nxts.append(later.get(job))
        if e == "start": later[job] = t
    for (t, lane, job, e, det, dur), nxt in zip(ev, reversed(nxts)):
        k = (lane, job)
        if e == "start": start[k] = t; seen[k] = []; continue
        tok = e in _TOKEN_ONLY_EVENTS
        if not (e in ("ok", "reviewed") or e in ("noop", "no_work") or e.startswith("fail") or e in ("quota", "stopped", *_TOKEN_ONLY_EVENTS)):
            seen.setdefault(k, []).append(e); continue
        st = (start.pop(k, None) if nxt is not None else start.get(k)) if tok else start.pop(k, None)   # a pause row keeps its start when no restart follows, so the later terminal still pairs with it
        yield job, lane, st is not None, st or t, t, e, det, dur, seen.get(k, []), nxt

def cause(ev, det, seen, tail):
    """Failure cause from the row, the job's earlier rows and the log tail: restart kills are their own bucket (not the lane's fault)."""
    if ev in ("noop", "no_work"): return "noop"
    if re.search(r"rc=-(9|15)\b", ev): return "restart"
    if any(w in ev for w in ("missing_output", "stale_output", "no_receipt")): return "missing_output"
    if "check_failed" in ev: return "check_failed"
    if ev == "fail blocked": return "blocked"
    if ev == "fail zdr_refused": return "zdr_refused"
    if ev.startswith("fail missing tool "): return "missing_tool"
    if ev.startswith("fail no systemd"): return "missing_systemd"
    if ev == "fail token_cap": return "token_cap"
    if ev == "fail cost_cap": return "cost_cap"
    txt = f"{ev} {det} {' '.join(seen)} {tail}".lower()
    for pat, lab in _CAUSE_RULES:
        if (lab == "timeout" and "rc=124" in ev) or re.search(pat, txt): return lab
    return "bad_format" if ev == "bad brief" else "other"   # no reason found: said as such, never filed under a named cause
def status_events(now, hours=72, unknown=None, dated_only=False):
    """(ts, lane, job, ev, det, dur) for STATUS rows of the last hours, dated rows exactly; undated uses out log mtime or goes to `unknown` (job, lane), never guessed."""
    text = _read_status()
    if not text: return   # no STATUS yet, or it vanished under a prune
    if not text.endswith("\n"): text = text.rpartition("\n")[0]
    nowts = now.timestamp()
    for line in text.splitlines():
        raw = line.split("\t")
        if len(raw) <= 3 or raw[1] in ("host", "go"): continue
        ep, _md, cells = _history.row_stamp(raw)
        if ep is None:
            if dated_only: continue
            job = cells[2] if len(cells) > 2 else ""
            ep = _log_ts(job, cells[1]) if job and job != "-" else None
            if ep is None:
                if unknown is not None and job and job != "-": unknown.append((job, cells[1]))
                continue
        if ep <= nowts + 60 and (nowts - ep) / 3600 <= hours:
            cells += [""] * (6 - len(cells))
            yield (dt.datetime.fromtimestamp(ep, dt.timezone.utc), *cells[1:6])
_RV_NODIFF = re.compile(r"-nodiff(?=(?:-cont|-retry|-rq\d*|-again\d*|-r\d+)*$)")


def _rv_base(job):
    """The reviewed job id inside an rv-/rv2-/rv3- review, or None; -nodiff is the review's modifier, not part of the target."""
    return _RV_NODIFF.sub("", m[1], count=1) if (m := re.match(r"rv\d*-(.+)$", job or "")) else None


def _review_job(job):
    """True for single-target and batch review jobs; rvb-* batches can span asks and never take one text mention's ask."""
    return bool(_rv_base(job) or (job or "").startswith("rvb-"))
def _known_submitter(con, brief):
    """A job's recorded submitter: its own row first, then its -cont/-retry base, ignoring rv's placeholder."""
    try:
        for b in (brief, _tp._base(brief)):
            r = con.execute("SELECT submitter FROM job_submitters WHERE id LIKE ? AND submitter!='rv' ORDER BY id DESC LIMIT 1", (f"{b}|%",)).fetchone()
            if r: return r[0]
    except sqlite3.Error: return None
    return None

def submitter(job, text, known=None):
    """Owner attribution: by: first, then an rv/rv2 review inherits its base job's submitter, the id prefix, a legacy source note, else 'unknown'."""
    if (by := _history.owner_part(_history.by_value(text) or "")) and by != "unknown": return by
    if (rv := _rv_base(job)): return (known(rv) if known else None) or "rv"
    if m := re.match(r"([A-Za-z][A-Za-z0-9_]*)-", job or ""): return m[1].lower()
    if m := _history.SOURCE_RE.search((text or "")[:400]): return _history.owner_part(m[1]) or "unknown"
    return "unknown"
def _failed(e, det, job):
    if e == "noop" and _T["routing"].noop_expected(_tp._base(job)): return False
    return e.startswith("fail") or e in ("quota", "bad brief", "stopped", "oom", "outage", "noop", "no_work")

def _ingest_failures_unlocked(now=None, lanes=None, hours=72):
    """Idempotent ingest of failed STATUS rows (attempts, brief metadata, blame) into failures."""
    now = now or dt.datetime.now(dt.timezone.utc); lanes = _T["_cfg_lanes"]() if lanes is None else lanes
    root, R, btext_at = _T["ROOT"], _T["routing"], _T["brief_text_at"]
    try: ev = list(status_events(now, hours))
    except OSError: return 0
    con, att, starts, recs, last_sha, carry = _T["connect"](), {}, {}, {}, {}, set()   # carry: bases a restart stopped; their resumed start is one attempt
    for t, lane, job, e, det, _dur in ev:
        det = det or ""
        b = _tp._base(job); sha_m = re.search(r"sha=([0-9a-f]+)", det); prior_sha = last_sha.get(b)
        if sha_m: last_sha[b] = sha_m[1]
        if e == "start":
            starts[(lane, job)] = t
            if b not in carry: att[b] = att.get(b, 0) + 1
            carry.discard(b); continue
        if not _failed(e, det, job) and not (e == "ok" and det.startswith("no-change")): continue   # a plain success needs no brief or log read
        text = btext_at(root, job) or (btext_at(root, b) if b != job else "")
        logp = root / "out" / f"{job}.{lane}.log"
        lg = _tp.oc2_plain(R.tail_bytes(logp, 6000))
        try:
            with logp.open("rb") as fh: head = fh.read(200).decode("utf-8", "replace")
        except OSError: head = ""
        cwd = re.match(r"cwd:\s*(\S+)", text); lm = re.search(r"^lane:\s*(\S+)", text, re.M)
        ltext = _ruling_log(root, job, lane, b, lg)   # the rulings may sit far above the log's end
        if e in ("noop", "no_work") and _noop_ok(b, text, ltext, expect_noop=(e == "noop")): continue   # its answer, not a lane no-op
        ok_noop = e == "ok" and det.startswith("no-change") and not nochange_accepted(root, job, lane) and ok_noop_row(job, text, cwd[1] if cwd else None, ltext, start=(ask := _ask_row_written(job, lane, det, starts.get((lane, job)) or t, root))[0], changed=ask[1])
        if not _failed(e, det, job) and not ok_noop: continue
        model, nbytes = _model_of(det, lanes.get(lane)), len(text.encode())
        bhead = _tp.scrub(text)[:400] if text and not _tp.KEY_RE.search(text) else ""
        detail = _tp.ANSI_RE.sub("", det or e)[:200] if e in ("bad brief", "stopped", "oom") else _tp.last_error(lg, det)
        dur_m = re.fullmatch(r"\s*(\d+)s?\s*", _dur or "")
        no_sha_advance = det.startswith("no-change") or bool(re.search(r"\bcommits=0\b", det)) or bool(sha_m and prior_sha == sha_m[1])
        sigterm_self = e == "fail rc=-15" and bool(dur_m) and int(dur_m[1]) <= 600 and no_sha_advance
        cause, blame = ("noop", "lane") if ok_noop else _tp.classify(e, det, head + "\n" + lg, job, nbytes, sigterm_self=sigterm_self)
        if (cause, blame) == ("cancelled", "self"): continue   # our own cancel, not one the provider made. Not a failure: every reader of this table would count it, up to drafting a fix brief
        if blame == "restart": carry.add(b)
        full = line = ""
        if cause == "crash":   # the provider's refusal can sit far above the tail; only opencode's own error line counts
            try: full = logp.read_text(errors="replace")
            except OSError: full = ""
            if line := _tp.concurrent_error(_tp.ANSI_RE.sub("", _tp.oc2_plain(full)), model):
                cause, blame, detail = "rate_limit_429", "provider", _tp.scrub(line)[:200]
        if cause == "rate_limit_429":
            lim = _tp.concurrent_limit(line) if line and _tp.concurrent_limit(line) is not None else _tp.concurrent_limit_own(full or lg, model)
            if lim is not None: detail = f"Too many concurrent requests (limit: {lim}) | {detail}"[:200]   # the limit sits past the 200-char cut
        if cause == "job_timeout": detail = _tp.timeout_detail(lg, det)
        sub_c, log_tail = (_tp.noop_subcause(e, det, lg, text), _tp.scrub(_tp.ANSI_RE.sub("", lg or ""))[-120:]) if cause == "noop" else (None, "")
        pm = re.search(r"-(cont|retry|rq)$", job or ""); att_n = att.get(b, 1)
        recs[(job, lane, att_n)] = [job, lane, model, _tp.iso(t), cause, _tp.scrub(detail), b, submitter(job, text),
            _tp.scrub(pathlib.Path(cwd[1]).name) if cwd else "", nbytes, _T["brief_type"](job, text), "rv" if job.startswith("rv") else "work",
            int(bool(lm and lm[1] != "any")), att_n, job[:pm.start()] if pm else None, blame, bhead, sub_c, log_tail]
    subs = {}
    for r in recs.values():
        if r[7] != "rv": subs.setdefault(r[0], r[7]); subs.setdefault(r[6], r[7])
    try:
        for bid, sub in con.execute("SELECT brief_id, submitter FROM job_submitters WHERE submitter!='rv'"): subs.setdefault(bid, sub)
    except sqlite3.Error: pass
    for r in recs.values():   # an rv/rv2 review is not its own submitter: inherit the reviewed base job's
        if (b := _rv_base(r[0])) and (sub := subs.get(b) or _known_submitter(con, b)): r[7] = sub
    n = 0
    for r in recs.values():
        job, lane, ts, cs, bid, sub = r[0], r[1], r[3], r[4], r[6], r[7]
        try:
            if con.execute("SELECT 1 FROM failures WHERE job=? AND lane=? AND cause=? AND abs(strftime('%s',ts)-strftime('%s',?))<=180 LIMIT 1", (job, lane, cs, ts)).fetchone(): continue   # retry echo within 3 minutes, not a new row
            cur = con.execute("""INSERT INTO failures (job, lane, model, ts, cause, detail, brief_id, submitter, repo, brief_bytes, brief_type, kind, has_lane_pin, attempt, parent, blame, brief_head, sub_cause, log_tail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job, lane, ts) DO UPDATE SET cause=excluded.cause, detail=excluded.detail, model=excluded.model, blame=excluded.blame, submitter=excluded.submitter, repo=excluded.repo, brief_id=excluded.brief_id, brief_bytes=excluded.brief_bytes, brief_type=excluded.brief_type, kind=excluded.kind, has_lane_pin=excluded.has_lane_pin, attempt=excluded.attempt, parent=excluded.parent, brief_head=excluded.brief_head, sub_cause=excluded.sub_cause, log_tail=excluded.log_tail WHERE failures.cause IS NOT excluded.cause OR failures.blame IS NOT excluded.blame OR failures.detail IS NOT excluded.detail OR failures.sub_cause IS NOT excluded.sub_cause OR failures.log_tail IS NOT excluded.log_tail""", r)
            n += cur.rowcount   # a re-classified row is one repair too, so a tick after a classifier fix reports it
            con.execute("INSERT OR IGNORE INTO job_submitters (id, submitter, brief_id) VALUES (?,?,?)", (f"{job}|{lane}|{ts}", sub, bid))
        except sqlite3.Error: pass
    con.execute("DELETE FROM failures WHERE cause='no_diff_rv'")   # stale rows from before rv no-change was a clean review
    con.execute("DELETE FROM failures WHERE cause='stopped_requeued' AND detail LIKE 'cancelled%'")   # filed before a cancel was told apart
    con.execute("UPDATE failures SET blame='restart' WHERE cause='stopped_requeued' AND blame!='restart'"); con.commit()
    for job, in con.execute("SELECT DISTINCT job FROM failures WHERE submitter='rv'").fetchall():   # a review filed before its base job was known
        if (who := _known_submitter(con, _rv_base(job) or "")): con.execute("UPDATE failures SET submitter=? WHERE job=? AND submitter='rv'", (who, job))
    con.commit()
    drops = []
    for rid, bid, job, lane in con.execute("SELECT rowid, brief_id, job, lane FROM failures WHERE cause='noop'").fetchall():
        bid = bid or ""
        lg = _tp.oc2_plain(R.tail_bytes(root / "out" / f"{job or bid}.{lane or ''}.log", 6000)) if job and lane else ""
        if _noop_ok(bid, btext_at(root, bid), _ruling_log(root, job or "", lane or "", bid, lg)):
            drops.append(rid)   # maintenance/report-only/ruled/already-done no-change is its answer, not a lane no-op
    for rid in drops: con.execute("DELETE FROM failures WHERE rowid=?", (rid,))
    con.commit(); con.close()
    return n


def ingest_failures(now=None, lanes=None, hours=72):
    """Serialize the failure-ingest pass with job ingest; a busy pass is skipped, never queued behind the writer."""
    with ingest_lock(_T["ROOT"]) as locked:
        if not locked: return 0
        return _ingest_failures_unlocked(now=now, lanes=lanes, hours=hours)


def _session_tool_calls(db, ids):
    """Tool part count from opencode.db for the given session ids; None when the db/table is unavailable."""
    if not ids: return None
    try:
        oc = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            if not oc.execute("select 1 from sqlite_master where name='part'").fetchone(): return None
            return sum(n for (n,) in oc.execute(f"select count(*) from part where session_id in ({','.join('?' * len(ids))}) and json_extract(data,'$.type')='tool' group by session_id", tuple(ids)))
        finally: oc.close()
    except (sqlite3.Error, OSError): return None

def session_vals(mm, db, since_ms):
    """jobs columns from the claimed sessions of one attempt."""
    if not mm: return {}
    dets = [s[5] for s in mm]; ids = [s[0] for s in mm]
    total = lambda k: sum(d[k] or 0 for d in dets) if any(d[k] is not None for d in dets) else None
    vals = {k: total(k) for k in ("tok_in_fresh", "tok_output", "tok_reasoning", "tok_cache_read", "tok_cache_write")}
    vals.update(session_ids=",".join(ids), model_res=next((d["model_res"] for d in dets if d["model_res"]), None),
                effort=next((v for d in dets for v in [d.get("variant")] if v not in (None, "", "-")), _T["THINK_DEFAULT"]))
    try:
        ms = [m for _p, _m, m in _tp.messages(db, since_ms, sessions=ids)]
        gt, gs, basis = _tp.gen_stats(ms)
        if gs: vals.update(gen_tokens=gt, gen_s=round(gs, 3), speed_basis=basis)
        wt, ttft = _tp.write_stats(ms)
        if wt: vals.update(write_tps=wt, ttft_s=ttft)
    except (sqlite3.Error, OSError, ValueError): pass
    tc = _session_tool_calls(db, ids)   # local OpenCode sessions keep their tool parts in opencode.db
    if tc is not None: vals["tool_calls"] = tc
    return vals

def box_vals(d, tps=None):
    """jobs columns from a box log's closing lines; old lines carry combined cache and tool-inclusive speed; tok_cache_read is exposed too so old rows are not called cache-less."""
    if not d: return {}
    if d["gen_ms"] is None:
        out = dict(tok_in_fresh=d["in"], tok_cache_read=d["cache"], tok_cache_combined=d["cache"], where_run="box")
        return out | (dict(gen_tokens=d["out"], gen_s=round(d["out"] / tps, 3), speed_basis="msg_incl_tool") if tps else {})
    model = d["model"] if d["model"] != "-" else None; var = d.get("variant")
    return dict(tok_in_fresh=d["in"], tok_cache_read=d["cr"], tok_cache_write=d["cw"], tok_reasoning=d["reason"], tok_output=d["out"] - d["reason"],
                model_res=None if (model or "").endswith("/auto") else model, effort=(var if var not in (None, "", "-") else _T["THINK_DEFAULT"]) if var is not None else None,
                gen_s=round(d["gen_ms"] / 1000, 3) if d["gen_tok"] else None, gen_tokens=d["gen_tok"] or None, speed_basis="msg_net" if d["gen_tok"] else None, where_run="box",
                write_tps=round(d["write_tok"] * 1000 / d["write_ms"], 2) if d.get("write_ms") else None, ttft_s=round(d["ttft_ms"] / 1000, 3) if d.get("ttft_ms") else None)

def _box_sources(job, lane, st, t, require_line=False):
    d = _tp.box_line(job, lane, st, t, log=False, root=_T["ROOT"])
    tps = _tp.box_tps(job, lane, st, t, root=_T["ROOT"])
    bv = _merge_vals(box_vals(d, tps), _tp.box_res(job, lane, st, t, root=_T["ROOT"]) or {}) if d or not require_line else {}
    if d and d.get("tool_calls") is not None: bv["tool_calls"] = d["tool_calls"]
    return d, tps, bv


def _settings_vals(job, lane, st, en=None):
    rec = _tp.settings_of(job, lane, st, root=_T["ROOT"])
    if rec and not rec.get("first_edit_ts"):
        ts = _tp.session_edit_ts(job, lane, st, en, root=_T["ROOT"])
        if ts: rec["first_edit_ts"] = ts
    return rec, {k: rec.get(k) for k in _SETTINGS_COLS} if rec else {}

def lane_tool(con, lane, L=None):
    """Tool for a lane from its config entry, else the latest lane_hist tool, else ''."""
    if L and L.get("tool"): return L["tool"]
    try:
        r = con.execute("SELECT tool FROM lane_hist WHERE lane=? ORDER BY ts DESC LIMIT 1", (lane,)).fetchone()
    except sqlite3.Error: r = None
    return (r[0] if r else "") or ""

def _tool_vals(con, job, lane, tool=None, L=None, st=None, en=None, cwd=None, head=None, homes=None, files=None):
    tool = tool or lane_tool(con, lane, L)
    try: text = (_T["ROOT"] / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: text = ""
    if tool == "codex":
        return _tp.codex_job_vals(job, lane, st, en, cwd=cwd, head=head, homes=homes, files=files, text=text)
    if tool == "devin":
        vals = _tp.devin_job_vals(job, lane, st, en)
        if str(vals.get("usage_note", "")).startswith("no-data:"):
            logged = _tp.tool_log_vals(tool, text, lane)
            if any(v is not None for k, v in logged.items() if k != "usage_note"):
                return logged
        return vals
    if not _tools.of(tool).log_usage: return {}
    return _tp.tool_log_vals(tool, text, lane)

def _apply_tool_vals(vals, tv, ti=None, to=None, tps=None):
    """(tokens_in, tokens_out, tps, columns) with an explicit usage_note marker and no invented zeros for absent fields."""
    if not tv: return ti, to, tps, {}
    cv = dict(tv); cost = cv.pop("cost_usd", None); csrc = cv.pop("cost_source", None)
    if ti is None and cv.get("tokens_in") is not None: ti = cv.pop("tokens_in")
    else: cv.pop("tokens_in", None)
    if to is None and cv.get("tokens_out") is not None: to = cv.pop("tokens_out")
    else: cv.pop("tokens_out", None)
    if tps is None and cv.get("tps") is not None: tps = cv.pop("tps")
    else: cv.pop("tps", None)
    if cost is not None: cv["_reported_cost"] = cost; cv["_reported_src"] = csrc
    return ti, to, tps, cv


def caller_of(text):
    """Caller attribution from a brief's by: header: its owner component, else None."""
    return _history.owner_part(_history.by_value(text)) or None

def outcome(job, lane, e, det, t, st, seen):
    """(brief fields, outcome fields) of one terminal STATUS event."""
    root = _T["ROOT"]
    f = next((p for d in ("done", "taken", "queue") if (p := root / d / f"{job}.md").exists()), None)
    text, q = "", None
    if f:   # a running job/prune can move the brief between the glob and the read
        try: text = f.read_text(errors="replace"); q = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc)
        except OSError: pass
    base = _tp._base(job)
    if not text:
        text = _T["brief_text_at"](root, job)   # parked/merged copies carry no queue time here; q above is only the exact running brief's mtime
        if not text and base != job: text = _T["brief_text_at"](root, base)
    logp = root / "out" / f"{job}.{lane}.log"
    lg = _tp.oc2_plain(_T["routing"].tail_bytes(logp, 6000)) if e in ("ok", "noop", "no_work") else ""
    ltext = _ruling_log(root, job, lane, base, lg)   # a residue job's rulings or an already-done answer may sit only in the log
    expected_noop = e in ("noop", "no_work") and _noop_ok(base, text, ltext, expect_noop=(e == "noop"))   # maintenance/report-only/ruled/already-done no-change is its answer, not a lane no-op
    ok = int(e in ("ok", "reviewed") or expected_noop)
    wait = _valid_wait(st, q)
    tail = _tp.oc2_plain(_T["routing"].tail_bytes(logp, 1500)) if not ok else ""
    cwd = re.match(r"cwd:\s*(\S+)", text); cwd_s = cwd[1] if cwd else None; btype = _T["brief_type"](job, text)
    accepted = e == "ok" and (det or "").startswith("no-change") and nochange_accepted(root, job, lane)
    ask_start, ask_changed = _ask_row_written(job, lane, det or "", st, root)
    ok_noop = ok and (det or "").startswith("no-change") and not accepted and ok_noop_row(job, text, cwd_s, ltext, start=ask_start, changed=ask_changed)
    if ok_noop: ok = 0
    kind = "rv" if job.startswith("rv") else "work"
    log_text = _log_text(root, job, lane) if ok and (kind == "rv" or btype in ("review", "scan")) else ""
    patch_text = _report_patch_text(root, job) if ok and (kind == "rv" or btype in ("review", "scan")) else ""
    rep = bool(_T["report_name"](text) and report_present(root, job, text, cwd_s))
    success = int(success_of(kind, btype, ok, det or "", text, log_text, rep, (accepted or _noop_ok(base, text, ltext)) if btype == "build" or (kind != "rv" and btype in ("review", "scan")) else False, patch_text) or e == "reviewed")
    if expected_noop: fail_cause = None
    elif ok_noop: fail_cause = "noop"
    elif e in ("held", "requeued"): fail_cause = e   # requeued/host-held attempts are a wait, not an unexplained failure
    elif e == "stopped": fail_cause = _tp.classify(e, det or e, "", job)[0]   # a stopped attempt keeps its own cause (stopped_requeued, cancelled, provider_retry)
    elif not ok: fail_cause = cause(e, det, seen, tail)
    elif not success: fail_cause = miss_cause(kind, btype, det or "", log_text or lg)
    else: fail_cause = None
    aid = (_header_ask_id(text) if _review_job(job) else ask_id_of(job, text)) or None
    return dict(text=text, cwd=cwd_s, q=q, wait=wait, btype=btype, kind=kind, ok=ok, fail_cause=fail_cause, success=success, caller=caller_of(text), ask_id=aid)

def insert_job(con, sid, job, lane, L, model, o, st, t, dur, **more):
    cols = dict(id=sid, job=job, lane=lane, provider=(L.get("model") or "").split("/")[0], model=model, kind=o["kind"], repo=pathlib.Path(o["cwd"]).name if o["cwd"] else "",
                brief_type=o["btype"], queued=_tp.iso(o["q"]) if o["q"] else None, started=_tp.iso(st), ended=_tp.iso(t), dur_s=int(dur[:-1]) if dur.endswith("s") and dur[:-1].isdigit() else (t - st).total_seconds(),
                wait_s=o["wait"], ok=o["ok"], fail_cause=o["fail_cause"], success=o["success"], landed=0, caller=o.get("caller"), ask_id=o.get("ask_id"), **more)
    return con.execute(f"INSERT OR IGNORE INTO jobs ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values())).rowcount
def _campaign_of(text):
    """The brief header's own campaign: id (campaign_from: filled ids are skipped)."""
    headers, _ = _brief.parse_headers(text)
    return None if headers.get("campaign_from") else headers.get("campaign") or None


_ASK_MENTION = re.compile(r"\bASKS?[ _#:-]*(?:row[ ]*)?#?(\d+[a-z]?)\b")


def _ask_id_of(tid, text):
    """Ask id a brief names when its header carries none: a bf-<row> job id, else the first ASKS/ASK id in the text."""
    if m := re.match(r"(?i)^bf-(\d+[a-z]?)(?:-|$)", tid or ""): return m.group(1).lower()
    m = _ASK_MENTION.search(text or "")
    return m.group(1).lower() if m else ""


_RB_REPLAY = re.compile(r"rb-swarm-(.+)$")


def _replay_brief(job):
    """The replayed brief inside a merge-train replay job id (rb-swarm-<brief>, rv-rb-swarm-<brief>), else None."""
    j = _rv_base(job) or job   # rv-rb-swarm-<brief> reviews name their replay
    m = _RB_REPLAY.match(j or "")
    return m.group(1) if m else None


def _replay_ask(con, root, job):
    """The ask a merge-train replay inherits from the brief it replays, else None."""
    brief = _replay_brief(job)
    if not brief: return None
    base = _tp._base(brief)
    row = con.execute("""SELECT ask_id FROM jobs WHERE ask_id IS NOT NULL AND ask_id<>'' AND (job IN (?,?) OR brief_id IN (?,?))
        ORDER BY ended DESC, rowid DESC LIMIT 1""", (brief, base, brief, base)).fetchone()
    if row: return row[0]
    text = _T["brief_text_at"](root, brief) or ""
    return ask_id_of(brief, text) or None


def _header_ask_id(text):
    """The canonical ASKS id in a brief's own campaign: header, else None."""
    headers, _body = _brief.parse_headers(text or "")
    return _brief.ask_id(headers.get("campaign") or "")


def ask_id_of(tid, text):
    """Canonical numeric ASKS id of a brief: its campaign header first (when that header is an ask), then a bf-<row> job id or an ASKS mention."""
    if aid := _header_ask_id(text): return aid
    return _brief.ask_id(_ask_id_of(tid, text))


def _fill_trace(con, now=None, days=7):
    """NULL-only fill of the traceability fields (asker, project/repo, ask id, campaign) from the brief header, STATUS-derived records and landing records; outcome stays with credit_lands/_sync_landed."""
    now = now or dt.datetime.now(dt.timezone.utc)
    root, btext_at = _T["ROOT"], _T["brief_text_at"]
    cut = _tp.iso(now - dt.timedelta(days=days))
    subs = {}
    for bid, sub in con.execute("SELECT brief_id, submitter FROM job_submitters WHERE submitter IS NOT NULL AND submitter!='rv'"):
        subs.setdefault(bid, sub)
    fails = {}
    for job, sub, repo in con.execute("SELECT job, submitter, repo FROM failures"):
        fails.setdefault(job, (sub, repo))
    rows = con.execute("SELECT id, job, lane, brief_id, caller, repo, ask_id FROM jobs WHERE ended>=? AND (caller IS NULL OR caller='' OR repo IS NULL OR repo='' OR brief_id IS NULL OR brief_id='' OR ask_id IS NULL)", (cut,)).fetchall()
    n = 0
    camp_cache = {}
    ups = []
    for rid, job, lane, brief, caller, repo, ask in rows:
        text = btext_at(root, job) or (btext_at(root, _tp._base(job)) if _tp._base(job) != job else "")
        base = _tp._base(job)
        sets, vals = [], []
        if not caller:
            c = caller_of(text)
            if not c and fails.get(job): c = fails[job][0]
            if not c and brief and subs.get(brief): c = subs[brief]
            if not c and base and subs.get(base): c = subs[base]
            if c and c not in ("unknown", "rv", "-"): sets.append("caller=?"); vals.append(c)
        if repo is None or repo == "":
            m = re.match(r"cwd:\s*(\S+)", text or "")
            fr = fails[job][1] if fails.get(job) else None
            r2 = pathlib.Path(m.group(1)).name if m else fr
            if r2 and r2 not in ("", "-", "unknown"): sets.append("repo=?"); vals.append(r2)
        if not brief:
            sets.append("brief_id=?"); vals.append(base or job)
        if ask is None:
            aid = (_header_ask_id(text) if _review_job(job) else _replay_ask(con, root, job) or ask_id_of(job, text) or (ask_id_of(base, text) if base != job else ""))
            if aid: sets.append("ask_id=?"); vals.append(aid)
        if sets: ups.append((rid, sets, vals))
    for rid, sets, vals in ups:
        n += con.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", (*vals, rid)).rowcount
    con.commit()
    prov_ups = []
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE ended>=? AND json_extract(coalesce(prov,'{}'),'$.campaign') IS NULL", (cut,)).fetchall():
        base = _tp._base(job)
        if job not in camp_cache:
            text = btext_at(root, job) or ""
            c = _campaign_of(text) or (_campaign_of(btext_at(root, base) or "") if base != job else None)
            if not c:
                auto = _ask_id_of(job, text) or (_ask_id_of(base, text) if base != job else "")
                if auto and not re.match(r"^rv\d?-|^rvb-", job or ""): c = auto
            camp_cache[job] = c
        c = camp_cache[job]
        if c: prov_ups.append((rid, c))
    for rid, c in prov_ups:
        n += con.execute("UPDATE jobs SET prov=json_set(coalesce(prov,'{}'),'$.campaign',?) WHERE id=? AND json_extract(coalesce(prov,'{}'),'$.campaign') IS NULL", (c, rid)).rowcount
    con.commit()
    # reviews carry no campaign header of their own: inherit the reviewed job's ask (rvb-* batches can span asks and stay null)
    ask_idx = {}
    for job, brief, ask, ended, rid in con.execute("SELECT job, brief_id, ask_id, ended, rowid FROM jobs WHERE ask_id IS NOT NULL AND ask_id<>''"):
        rec = (ended is not None, ended or "", rid, ask)
        for k in dict.fromkeys((job, brief) if brief else (job,)):
            slot = ask_idx.setdefault(k, rec)
            ask_idx[k] = rec if rec[:3] > slot[:3] else slot   # ORDER BY ended DESC, rowid DESC LIMIT 1, one scan
    ask_ups = []
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE ended>=? AND ask_id IS NULL AND job LIKE 'rv%'", (cut,)).fetchall():
        target = _rv_base(job)
        if not target: continue
        target_base = CHAIN.sub("", target)
        cands = [ask_idx[k] for k in (target, target_base) if k in ask_idx]
        row = max(cands)[3] if cands else None
        if row: ask_ups.append((rid, row))
        elif (aid := _replay_ask(con, root, job)): ask_ups.append((rid, aid))
    for rid, aid in ask_ups:
        n += con.execute("UPDATE jobs SET ask_id=? WHERE id=? AND (ask_id IS NULL OR ask_id='')", (aid, rid)).rowcount
    con.commit()
    n += fill_review_links(con, cut) + backfill_stamps(con, cut)
    # outcome from landing records: landed tasks keep their merge sha
    n += con.execute("""UPDATE task SET landed_sha=coalesce(landed_sha,
        (SELECT merge_sha FROM lands WHERE lands.branch=task.branch AND merge_sha IS NOT NULL ORDER BY ts DESC LIMIT 1),
        (SELECT j.head_sha FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE l.branch=task.branch AND j.head_sha IS NOT NULL AND j.head_sha<>'' ORDER BY l.ts DESC LIMIT 1))
        WHERE state='landed' AND landed_sha IS NULL
          AND ((SELECT merge_sha FROM lands WHERE lands.branch=task.branch AND merge_sha IS NOT NULL ORDER BY ts DESC LIMIT 1) IS NOT NULL
            OR (SELECT j.head_sha FROM lands l JOIN jobs j ON j.id=l.job_row_id WHERE l.branch=task.branch AND j.head_sha IS NOT NULL AND j.head_sha<>'' LIMIT 1) IS NOT NULL)""").rowcount
    con.commit()
    # unclassified ok rows: an ok row that was not a success carries its cause (ASKS 916 leftovers outside the tick's 72 h window)
    smap = {}
    for line in _read_status().splitlines():
        parts = line.split("\t")
        if len(parts) > 4 and parts[2] != "-": smap[(parts[2], parts[1])] = parts
    fc_ups = []
    for rid, job, lane, btype, kind in con.execute("SELECT id, job, lane, brief_type, kind FROM jobs WHERE ended>=? AND ok=1 AND coalesce(success,0)=0 AND fail_cause IS NULL", (cut,)).fetchall():
        row = smap.get((job, lane)) or smap.get((_tp._base(job), lane))
        det = row[4] if row and len(row) > 4 else ""
        lg = _log_text(root, job, lane, row[6] if row and len(row) > 6 else None)
        text = btext_at(root, job) or ""
        if _noop_ok(_tp._base(job), text, lg, expect_noop=False): continue   # the brief's own no-change answer is not a failure
        fc = miss_cause(kind, btype or "", det, lg)
        if fc: fc_ups.append((fc, rid))
    for fc, rid in fc_ups:
        n += con.execute("UPDATE jobs SET fail_cause=? WHERE id=? AND fail_cause IS NULL", (fc, rid)).rowcount
    con.commit()
    n += fill_drop_reasons(con, root)
    con.commit()
    return n


def fill_drop_reasons(con, root=None):
    """Store the latest dropped.tsv disposition on every matching job's drop_reason (the branch's own record wins); a 'landed' drop is not waste and stays NULL."""
    try:
        lines = (pathlib.Path(root or _T["ROOT"]) / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError:
        return 0
    last = {}
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        c = line.split("\t")
        br, why = c[0].strip(), (c[1].strip() if len(c) > 1 else "")
        job = re.sub(r"^[^/]+/", "", br)
        job = re.sub(r"-(?:swarm|train|rs)$", "", job)
        if job and job != "-":
            last[job] = why
    rank = {job: i for i, job in enumerate(last)}   # a row named by two entries takes the later one
    changed = []
    for rid, job, bid, old in con.execute("SELECT id, job, brief_id, drop_reason FROM jobs"):   # one scan, not one per dropped.tsv name
        hit = max((k for k in (job, bid) if k in rank), key=rank.get, default=None)
        if hit is None: continue
        why = last[hit]
        val = None if why.lower().startswith("landed") else (why or None)
        if val != old: changed.append((val, rid))
    con.executemany("UPDATE jobs SET drop_reason=? WHERE id=?", changed)
    return len(changed)


def fill_review_links(con, cut=None):
    """NULL-only fill of jobs.review_job_id: the review job ids (rv-/rv2- single-target) whose reviewed job is this build row."""
    rows = con.execute("SELECT id, job, ended FROM jobs WHERE job LIKE 'rv%' AND job NOT LIKE 'rvb-%'").fetchall()
    links, order = {}, {}
    for rid, job, ended in rows:
        tgt = _rv_base(job)
        if not tgt: continue
        base = CHAIN.sub("", tgt)
        links.setdefault(base, []).append(job)
        order.setdefault(job, ended or "")
    want = {}
    for rank, (base, ids) in enumerate(links.items()):
        want[base] = (rank, ",".join(sorted(set(ids), key=lambda j: (order.get(j) or "", j))))
    ups = []   # one pass over the rows: an UPDATE per base scanned the whole table each time
    for rid, job in con.execute("SELECT id, job FROM jobs WHERE review_job_id IS NULL AND job IS NOT NULL").fetchall():
        parts = job.split("-")
        hits = [want[p] for i in range(1, len(parts) + 1) if (p := "-".join(parts[:i])) in want]
        if hits: ups.append((min(hits)[1], rid))
    con.executemany("UPDATE jobs SET review_job_id=? WHERE id=?", ups)
    con.commit()
    return len(ups)


def _stamp_start(rec):
    try: return dt.datetime.fromtimestamp(float(rec.get("started")), dt.timezone.utc)
    except (TypeError, ValueError, AttributeError): return None

def _scan_sig(path):
    try:
        st = pathlib.Path(path).stat()
        return [st.st_mtime_ns, st.st_size, st.st_ino]
    except OSError:
        return None


def backfill_stamps(con, cut):
    """NULL-only fill of the stage stamps from the job's own settings record when ingest missed it."""
    root = pathlib.Path(_T["ROOT"]); n = 0; reads = []
    try:
        cache = sqlite3.connect(root / ".stamp_scan_cache.db")
        cache.execute("CREATE TABLE IF NOT EXISTS scan (id TEXT PRIMARY KEY, sig TEXT NOT NULL)")
        seen = dict(cache.execute("SELECT id, sig FROM scan").fetchall())
    except (OSError, sqlite3.Error):
        cache, seen = None, {}
    try:
        code_sig = [str(_scan_sig(pathlib.Path(__file__))), str(_scan_sig(pathlib.Path(_tp.__file__)))]
        scanned = []
        for rid, job, lane, ended in con.execute("SELECT id, job, lane, ended FROM jobs WHERE ended>=? AND (first_edit_ts IS NULL OR tests_started IS NULL OR tests_ended IS NULL)", (cut,)).fetchall():
            settings_p = root / "out" / f"{job}.{lane}.json"; session_p = root / "out" / f"{job}.{lane}.session.json"
            sig = json.dumps([code_sig, _scan_sig(settings_p), _scan_sig(session_p)], separators=(",", ":"))
            if seen.get(rid) == sig: continue
            try:
                rec = json.loads(settings_p.read_text())
            except (OSError, ValueError):
                scanned.append((sig, rid)); continue
            vals = {k: rec.get(k) for k in ("first_edit_ts", "tests_started", "tests_ended") if rec.get(k) is not None}
            st0 = _stamp_start(rec)
            try: en_r = _epoch(ended) if ended else None
            except ValueError: en_r = None
            if not ended or en_r is None: en_r = False   # no parsable end: the window cannot be bounded, stamp nothing
            if not vals.get("first_edit_ts") and st0 is not None and en_r is not False and (ts := _tp.session_edit_ts(job, lane, st0, en_r, root=root)):
                vals["first_edit_ts"] = ts
            if vals: reads.append((rid, vals))
            scanned.append((sig, rid))
        for rid, vals in reads:
            n += enrich(con, rid, vals, "settings file")
        con.commit()
        if cache is not None:
            cache.executemany("INSERT OR REPLACE INTO scan (sig, id) VALUES (?,?)", scanned)
            cache.commit()
    finally:
        if cache is not None: cache.close()
    return n


def fill_live(con, root):
    """NULL-only fill of lands.live_ts from the swarm checkout's deploy log: the first deploy whose release holds the merge commit."""
    from swarm.core import release as _release
    deploys = [(r[0], r[1]) for r in _release.history(root) if len(r) > 2 and r[2] == "deploy"]
    if not deploys: return 0
    try:
        gdir = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True, timeout=60).stdout.strip()
        if gdir and not os.path.isabs(gdir): gdir = str(pathlib.Path(root) / gdir)
    except Exception:
        gdir = ""
    if not gdir: return 0
    todo = [(brief, sha) for brief, repo, sha in con.execute("SELECT brief_id, repo, merge_sha FROM lands WHERE outcome IS NULL AND coalesce(merge_sha,'')<>'' AND live_ts IS NULL").fetchall()
            if repo and os.path.realpath(repo) == os.path.realpath(gdir)]
    if not todo: return 0
    # one read of the commit graph and one batch resolve: a git call per landed row and deploy never finishes
    names = sorted({name for _ts, name in deploys} | {sha for _b, sha in todo})
    try:
        graph = subprocess.run(["git", "-C", str(root), "rev-list", "--parents", "--all"], capture_output=True, text=True, timeout=120).stdout
        found = subprocess.run(["git", "-C", str(root), "cat-file", "--batch-check=%(objectname)"], input="".join(x + "^{commit}\n" for x in names),
                               capture_output=True, text=True, timeout=120).stdout.splitlines()
    except Exception:
        return 0
    full = {x: out for x, out in zip(names, found) if " " not in out}
    parents = {c: p for c, *p in (line.split() for line in graph.splitlines())}
    first = {}   # commit: time of the first deploy whose release holds it
    for ts, name in deploys:
        stack = [full.get(name)]
        while stack:
            c = stack.pop()
            if c in parents and c not in first:
                first[c] = ts; stack.extend(parents[c])
    n = 0
    for brief, sha in todo:
        ts = first.get(full.get(sha))
        if ts: n += con.execute("UPDATE lands SET live_ts=? WHERE brief_id=? AND live_ts IS NULL", (ts, brief)).rowcount
    con.commit()
    return n


def fill_after_lands(con, root=None):
    """Delegate after-landing outcomes to core.landing.after, passing telemetry's configured root."""
    from swarm.core.landing import after as _after
    return _after.fill_after_lands(con, root if root is not None else _T["ROOT"])


def _ingest_recorder(con, sess, tps, lanes, root, db, since, claimed, used, near_rows, remember_near, job_cwd, cx_homes, cx_files, claude_recs, now):
    tps_seen = set()
    def ensure_tps(mm):
        """Read message totals only for sessions a new row claims; the unmatched 72-hour message scan is not input to any row."""
        missing = [s[0] for s in mm if s[0] not in tps_seen]
        if not missing: return
        try:
            for _p, _m, m in _tp.messages(db, since, sessions=missing, net=False):
                if m["dur"] and m["out"]: o = tps.setdefault(m["sid"], [0, 0]); o[0] += m["out"]; o[1] += m["dur"]
        except (sqlite3.Error, OSError): pass
        tps_seen.update(missing)
    def record(own, st, t, lane, job, e, det, dur, sn, nxt):
        mm = _match_sessions(sess, job, lane, st, t, claimed, nxt)
        if e in _TOKEN_ONLY_EVENTS and not mm and not any((root / "out" / f"{job}.{lane}{suf}").exists() for suf in (".log", ".box.log")): return
        ts = _tp.iso(t)
        L0 = lanes.get(lane)
        near = near_rows(job, lane, t)
        row = next((r for r in near if r[0] not in used), None if own or not near else near[0])   # an end with no start of its own is an echo
        if row:
            used.add(row[0])   # NULL-only enrich of a row still missing figures, on the matched row's own id
            late = (now - t).total_seconds() <= LATE_INGEST_H * 3600   # retry late fills only while the job ended recently enough that the figures can still arrive
            if any(v is None for v in row[1:-3]) and late:
                sv, d, _, bv, srec, rv = _collect_sources(job, lane, st, t, mm, db, since, claimed)
                if row[-4] is None and row[1]:   # rows already claiming their sessions still get their tool count
                    tc = _session_tool_calls(db, [s for s in row[1].split(",") if s])
                    if tc is not None: sv["tool_calls"] = tc
                oc = _tp.oc2_log(job, lane, root=root) if not mm and not d else None
                if oc:
                    bv = _merge_vals(bv, _tp.oc2_vals(oc)); bv.update(tokens_in=oc["inp"] or None, tokens_out=(oc["out"] + oc["reason"]) or None)
                tv = _tool_vals(con, job, lane, L0.get("tool") if L0 else None, L0, st, t,
                                cwd=(srec or {}).get("cwd") or job_cwd.get(job),
                                head=row[7] or (srec or {}).get("base_sha"), homes=cx_homes, files=cx_files)
                if vals := _merge_vals(sv, bv, rv, tv):
                    enrich(con, row[0], vals, "late ingest")
                    con.commit()   # the outcome re-check below reads briefs/logs outside the write lock
            if e.startswith("fail") or e == "quota":   # a classifier fix re-labels old rows on the next tick
                if (fc := outcome(job, lane, e, det, t, st, sn)["fail_cause"]) is not None:
                    con.execute("UPDATE jobs SET fail_cause=? WHERE id=? AND fail_cause IS NOT ?", (fc, row[0], fc))
            elif row[-3] == 1 and row[-2] == 0:   # an ok row that was not a success: re-check and label on the next tick
                o = outcome(job, lane, e, det, t, st, sn)
                con.execute("UPDATE jobs SET success=?, fail_cause=? WHERE id=?", (o["success"], o["fail_cause"], row[0]))
            con.commit(); return
        sid = f"{job}|{lane}|{ts}"; used.add(sid)
        o = outcome(job, lane, e, det, t, st, sn)
        if _replay_brief(job) is not None and (ra := _replay_ask(con, root, job)): o["ask_id"] = ra
        L = L0 or {}; model = _model_of(det, L)
        ensure_tps(mm)
        text, cwd, tp = o["text"], o["cwd"], [tps[s[0]] for s in mm if s[0] in tps]
        if cwd: job_cwd.setdefault(job, cwd)
        cl = _tp.claude_job_records(cr, job, st, t, cwd) if _tp.claude_lane(L) and (cr := claude_recs()) else []
        cti, cto, cv = _tp.claude_sums(cl)
        sq = _tp.log_totals(job, lane, L.get("tool"), root=root); usage = sq and sq[1:3]
        bt = _tp.box_tokens(job, lane, st, t, _T["_cfg_lanes"]().get(lane) if L0 is None else L0, root=root) or usage
        oc = _tp.oc2_log(job, lane, root=root); ov = _tp.oc2_vals(oc) if oc else {}
        hi, ho = (sum(s[2] for s in mm), sum(s[3] for s in mm)) if mm else (cti, cto)
        if not mm and not bt and oc: hi, ho = oc["inp"], oc["out"] + oc["reason"]
        bi, bo = bt or (0, 0)   # a job with no box log has no box tokens
        ti, to = (bi or 0) + (hi or 0) or None, (bo or 0) + (ho or 0) or None
        reported = sum(s[4] or 0 for s in mm) if mm else (sq[0] if sq else (oc["cost"] or None if oc else None))
        # read every source before the first write so the write lock is never held for I/O
        sv, _, btps, bv, rec, _rv = _collect_sources(job, lane, st, t, mm, db, since, claimed)
        tv = _tool_vals(con, job, lane, L.get("tool"), L0, st, t, cwd=(rec or {}).get("cwd") or cwd,
                        head=(rec or {}).get("base_sha"), homes=cx_homes, files=cx_files)
        ti, to, tv_tps, tvr = _apply_tool_vals({}, tv, ti, to, None)
        tv_note = tvr.pop("usage_note", None)
        if tvr.get("tokens_est") is not None and (ti is not None or to is not None):
            tvr.pop("tokens_est")   # an estimate never shares a row with measured token totals
            if tv_note and tv_note.startswith("estimated:"):
                tv_tool = L.get("tool") or lane_tool(con, lane, L0)
                tv_note = "estimated discarded: " + (f"{tv_tool}/{lane}" if lane and lane != tv_tool else tv_tool)
        tv_cost = tvr.pop("_reported_cost", None)
        if tv_cost is not None: reported = (reported or 0) + tv_cost
        tvr.pop("_reported_src", None)
        if bt and mm and reported: reported += _tp.job_cost(L0, bt[0], bt[1])[0] or 0
        ccost = sum(r["cost_usd"] for r in cl)
        if ccost: reported = (reported or 0) + ccost   # Claude's list cost is kept even on a plan lane (list_usd)
        cost, csrc, lst = _tp.claude_job_cost(L, ti, to, reported, ccost, claude_only=bool(not mm and not bt and cl))
        if tv_cost is not None: cost, csrc = round(float(tv_cost), 8), "reported"
        if mr := _tp.media_receipt(job, root=root):
            charge = mr.get("settled_charge_usd") if mr.get("settled_charge_usd") is not None else mr.get("booked_usd")
            if type(charge) in (int, float) and math.isfinite(charge) and charge > 0:
                before = cost or 0.0; cost = round(before + float(charge), 8)
                if not before or csrc in ("plan", "free", "unknown"): csrc = "reported" if mr.get("charge_source") in ("response", "cache") else "estimated"
        sq_gen = bool(sq and sq[2] and sq[3])
        if usage: cv = _merge_vals(cv, dict(tok_in_fresh=sq[1], tok_output=sq[2], gen_tokens=sq[2] if sq_gen else None, gen_s=sq[3] if sq_gen else None, speed_basis="log_wall" if sq_gen else None))
        if e in _TOKEN_ONLY_EVENTS and ti is None and to is None: return   # a held/requeued attempt without its own tokens is not a jobs row
        sub = submitter(job, text, lambda b: _known_submitter(con, b))
        tps_v = sum(a for a, _ in tp) / sum(b for _, b in tp) if tp else btps or (sq[2] / sq[3] if sq_gen else None) or tv_tps
        tvr.setdefault("usage_note", tv_note)
        insert_job(con, sid, job, lane, L, model, o, st, t, dur, tokens_in=ti, tokens_out=to, tps=tps_v, cost_usd=cost, cost_source=csrc, list_usd=lst, **tvr)
        con.execute("INSERT OR IGNORE INTO job_submitters (id, submitter, brief_id) VALUES (?,?,?)", (sid, sub, _tp._base(job)))
        if rec:   # the effective model/settings the runner recorded at start (jobs.model is the lane's configured one)
            js_cols = ("model_eff", "boost", "variant", "speed", "cap", "running", "price_mult", "load", "where_run", "model_pin", "frame", "surge", "host_reason", "codemode", "spotlight")
            con.execute("INSERT OR IGNORE INTO job_settings (id, job, lane, started, model_eff, boost, variant, speed, cap, running, price_mult, load, where_run, model_pin, frame, surge, host_reason, codemode, spotlight) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, job, lane, _tp.iso(st), *(int(bool(rec.get(c))) if c in ("boost", "surge", "codemode", "spotlight") else rec.get(c) for c in js_cols)))
        fill(con, lanes, [sid], rec, live=True)
        enrich(con, sid, _merge_vals(sv, bv, cv, ov)); remember_near(sid, job, lane)
        con.commit()   # every source is read: a partial one never hides the rest
    return record

def _ingest_unlocked(now=None, lanes=None, db=None, hours=72):
    """Idempotent: finished jobs (ok, fail*, quota rows) from STATUS joined to opencode sessions by work/<job> directory and time."""
    db = _T["OCDB"] if db is None else db; root = _T["ROOT"]; began = _time.time()
    now = now or dt.datetime.now(dt.timezone.utc); lanes = lanes if lanes is not None else _T["_cfg_lanes"]()
    try: status_at = _history.status_file(root).stat().st_mtime
    except OSError: status_at = began   # no ledger yet: any row written during this pass must still be newer
    ev, con, n = list(status_events(now, hours)), _T["connect"](), 0
    _repair_undated(con, now); con.commit()
    sess, tps, since = {}, {}, int((now.timestamp() - hours * 3600) * 1000)
    try:
        sess = _T["read_sessions"](db, since)
    except (sqlite3.Error, OSError): pass
    has_claude = any(_tp.claude_lane(l) for l in lanes.values())   # no Claude lane (or a test lane set): never read the transcripts
    cx_homes = cx_files = None
    if any(isinstance(l, dict) and l.get("tool") == "codex" for l in lanes.values()):
        cx_homes = _tp._codex_homes()
        cx_files = _tp.codex_rollout_files(home=cx_homes)   # one scan per pass, not one per codex job
    job_cwd, _cr = {}, []
    def claude_recs():
        if not _cr: _cr.append(_claude_records_cached(root, max_age_d=hours / 24 + 1))
        return _cr[0]
    try:
        _T["sync_lanes"](con, lanes, now); con.commit()
        claimed, used = _claimed(con), set()   # used: a row stands for one STATUS end, so a retry 2 minutes later is its own attempt
        near_cols = "id, session_ids, gen_s, tok_output, tok_cache_read, tok_reasoning, model_res, base_sha, head_sha, mem_peak_kb, cpu_s, box_mem_peak_kb, box_cpu_s, tool_calls, ok, success, fail_cause"
        near_cut = _tp.iso(now - dt.timedelta(seconds=hours * 3600 + 300))
        near_ix = collections.defaultdict(list)
        for r in con.execute(f"SELECT {near_cols}, job, lane, strftime('%s', ended) FROM jobs WHERE ended>=?", (near_cut,)).fetchall():
            near_ix[(r[-3], r[-2])].append((r[:17], float(r[-1] or 0)))
        def near_rows(job, lane, t):
            x = t.timestamp()
            rows = [(r, abs(ep - x)) for r, ep in near_ix.get((job, lane), []) if abs(ep - x) <= 120]
            return [r for r, _d in sorted(rows, key=lambda z: z[1])]
        def remember_near(sid, job, lane):
            r = con.execute(f"SELECT {near_cols}, job, lane, strftime('%s', ended) FROM jobs WHERE id=?", (sid,)).fetchone()
            if r: near_ix[(r[-3], r[-2])].append((r[:17], float(r[-1] or 0)))
        record = _ingest_recorder(con, sess, tps, lanes, root, db, since, claimed, used, near_rows, remember_near, job_cwd, cx_homes, cx_files, claude_recs, now)
        for job, lane, own, st, t, e, det, dur, sn, nxt in _terminals(ev):
            try:
                for attempt in range(2):   # one busy-timeout expiry is retried; the row is not dropped for a passing writer
                    used_before, claimed_before = set(used), set(claimed)
                    try:
                        record(own, st, t, lane, job, e, det, dur, sn, nxt)
                        break
                    except sqlite3.OperationalError as ex:
                        try: con.rollback()
                        except sqlite3.Error: pass
                        used.clear(); used.update(used_before)
                        claimed.clear(); claimed.update(claimed_before)
                        if "locked" not in str(ex).lower() or attempt: raise
                        _time.sleep(0.2)
            except Exception as ex:   # one bad job row is reported and skipped, never stops the pass
                try: con.rollback()
                except sqlite3.Error: pass
                _tlog(dt.datetime.now(dt.timezone.utc), lane, job, f"bad row skipped: {type(ex).__name__}: {_tp.scrub(str(ex))[:200]}")
        _fill_trace(con, now)
        _finalize_jobs(con, lanes, now); con.commit()
        stamp = root / ".claude_usage_ts"   # the day/model table is rebuilt at most hourly: a scan reads recent multi-GB transcripts (~20 s)
        if has_claude and not (stamp.exists() and _time.time() - stamp.stat().st_mtime < 3600):
            cu_cols = ("day", "model", "messages", "tokens_in", "tokens_out", "cache_read", "cache_write", "cost_usd")
            # a day's row is the sum over every transcript that holds messages of that day (closed, old and subagent sessions
            # under ~/.claude/projects included), each message id counted once; files touched in the last 30 days cover it, and
            # the merge below never lets a later partial scan shrink a day.
            recs = [r for r in _claude_records_cached(root, max_age_d=30) if r["day"] in _claude_days(now, 9)]
            _merge_claude_noshrink(con, "claude_usage", ("day", "model"), cu_cols, _tp.claude_usage(records=recs))
            con.commit()
            prows, psess = _tp.claude_usage_proj(records=recs)
            cp_cols = ("day", "project", *cu_cols[1:])
            _merge_claude_noshrink(con, "claude_usage_proj", ("day", "project", "model"), cp_cols, prows)
            _merge_claude_noshrink(con, "claude_usage_proj_sess", ("day", "project"), ("day", "project", "sessions"), [dict(day=k[0], project=k[1], sessions=v) for k, v in sorted(psess.items())])
            con.commit()
            try: stamp.write_text("")
            except OSError: pass
        gw = {v.get("gateway", k): k for k, v in lanes.items()}
        for line in _T["_lines"]("POOL_USAGE.tsv"):
            p = line.split()
            if len(p) < 4 or not p[0].isdigit(): continue
            t0, ln = _tp.iso(dt.datetime.fromtimestamp(int(p[0]), dt.timezone.utc)), gw.get(p[1], p[1])
            for kv in p[3:]:
                w, _, v = kv.partition("=")
                if w == "balance":   # vercel credit balance (runner), an account flag and not a quota window
                    con.execute("INSERT OR IGNORE INTO account_flag (ts, lane, flag, value) VALUES (?,?,?,?)", (t0, ln, "vercel_balance", v)); continue
                try: fv = float(v)
                except ValueError: continue
                if w == "pass": con.execute("INSERT OR IGNORE INTO account_flag (ts, lane, flag, value) VALUES (?,?,?,?)", (t0, ln, "pass_remaining", f"{1 - fv:.4f}"))
                con.execute("INSERT OR IGNORE INTO meter (ts, lane, window, used_frac, remaining, spend) VALUES (?,?,?,?,?,NULL)", (t0, ln, w, fv, 1 - fv))
        con.commit()
        _T["ingest_meter_readings"](con, _T["ROOT"], lanes, now)
        for line in _T["_lines"]("POOL_TUNE.tsv")[1:]:
            p = line.split("\t")
            if len(p) >= 5: con.execute("INSERT OR IGNORE INTO tune (ts, lane, old, new, reason) VALUES (?,?,?,?,?)", p[:5])
        con.commit()   # git proofs take seconds: never under the write lock
        _T["credit_lands"](con, now=now, cwds=job_cwd)
        con.commit()   # landing rows are written: the git reads in fill_live/fill_after_lands run outside the write lock
        try: fill_live(con, _T["ROOT"])
        except Exception as exc: logging.getLogger(__name__).debug("fill_live failed: %s", type(exc).__name__)
        try: fill_after_lands(con, _T["ROOT"])
        except Exception as exc: logging.getLogger(__name__).debug("fill_after_lands failed: %s", type(exc).__name__)
        _T["lp"].copied_cache_flush()
        con.commit()   # release the write lock before the study rollup reads transcripts and rewrites swarm_day
        try:
            if TOKEN_USAGE:
                rollup_day(None, con, db)   # the token-usage study's daily numbers (swarm_day)
                con.commit()   # the STATUS re-reads in box_fill do not run under the rollup's writes
        except Exception as e:   # the study's scripts live in another repo: without them swarm_day keeps its last rows and the jobs still count
            con.rollback()
            _tlog(now, "-", "-", f"swarm_day rollup skipped: {type(e).__name__}: {e}")
        _T["box_fill"](con, now); _T["hamster_fill"](con)
        n = con.execute("SELECT count(*) FROM jobs").fetchone()[0]
        con.commit()
    finally: con.close()
    try:
        stamp_path = pathlib.Path(root) / STAMP
        stamp_path.write_text(f"{_time.time() - began:.1f}")
        os.utime(stamp_path, (status_at, status_at))   # mark the ledger this pass read: a row appended during it stays newer than the stamp
    except OSError: pass
    return n


def ingest(now=None, lanes=None, db=None, hours=72):
    """Serialize every ingest caller (ops tick, report read, scorecard); a busy pass returns 0 instead of waiting or duplicating the scan."""
    with ingest_lock(_T["ROOT"]) as locked:
        if not locked: return 0
        return _ingest_unlocked(now=now, lanes=lanes, db=db, hours=hours)

TOKEN_USAGE = os.environ.get("TOKEN_USAGE_DIR") or _config.site_path("token_usage")   # the study's scripts; unset: no study
STAMP = ".telemetry_ingested"   # its time is the last ingest, its text the seconds that took
LOCK = ".telemetry_ingest.lock"   # ingest() holds this non-blocking exclusive flock; ready() uses the same guard
LATE_INGEST_H = 6   # late figure fills retry only while the job ended this recently; older rows keep their insert-time fill

def _study():
    d = str(TOKEN_USAGE)
    if d not in sys.path: sys.path.append(d)
    import delegate_yield, build_daily, commit_sweep
    return delegate_yield, build_daily, commit_sweep

def _study_tokens(acc, db, since_day, de, bi):
    """Per UTC day and study lane: tokens and sessions of every opencode session since since_day (no 72 h window); each distinct model string gets one probe session on its own day so the result day names it."""
    if not os.path.isfile(db): return
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        raws = [r[0] for r in con.execute("SELECT DISTINCT model FROM session")]
        rows = con.execute("""SELECT model, date(time_created/1000,'unixepoch') d, count(*), sum(coalesce(tokens_input,0)), sum(coalesce(tokens_output,0)), sum(coalesce(tokens_reasoning,0)), sum(coalesce(tokens_cache_read,0)), sum(coalesce(tokens_cache_write,0)), sum(cost) FROM session WHERE date(time_created/1000,'unixepoch') >= ? GROUP BY model, d""", (since_day,)).fetchall()
    finally: con.close()
    by_day, probes = {}, []
    for i, raw in enumerate(raws):
        d = dt.datetime(2026, 6, 1, 12, tzinfo=dt.timezone.utc) + dt.timedelta(days=i)
        by_day[d.date().isoformat()] = raw
        probes.append((raw, int(d.timestamp() * 1000)))
    with tempfile.TemporaryDirectory() as tmp:
        pdb = pathlib.Path(tmp) / "probe.db"; pc = sqlite3.connect(pdb)
        pc.execute("CREATE TABLE session (model TEXT, time_created INTEGER, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER, cost REAL)")
        pc.executemany("INSERT INTO session (model, time_created, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, cost) VALUES (?,?,1,1,0,0,0,NULL)", probes)
        pc.commit(); pc.close()
        pacc = collections.defaultdict(de.blank)
        de.opencode_tokens(pacc, str(pdb), bucket=lambda d: d, by_model=True)
    probe = {by_day[day]: (lane, model) for (lane, model, day) in pacc if day in by_day}
    for raw, day, n, ti, to, tr, cr, cw, cost in rows:
        lane, model = probe.get(raw, (None, None))
        if not lane or lane not in bi.LANE_COLUMN: continue   # the study's token lanes only
        a = acc[(day, lane, model)]
        for k, v in (("sessions", n), ("tokens_in", ti), ("tokens_out", to), ("tokens_reasoning", tr), ("tokens_cache_read", cr), ("tokens_cache_write", cw), ("tokens_total", ti + to + tr + cr + cw)):
            a[k] = a.get(k, 0) + v
        if cost is not None: a["cost_usd"] = (a.get("cost_usd") or 0.0) + cost

def _study_landed(acc, since_day, repo, de, cs):
    """Per UTC author day: commits on main's first-parent line and their code lines, by the co-author trailer (author text as fallback)."""
    rs, us = "\x1e", "\x1f"
    fmt = rs + us.join(["%H", "%aI", "%an", "%P", "%B"]) + us + "END"
    since = (dt.date.fromisoformat(since_day) - dt.timedelta(days=2)).isoformat()   # margin: git filters on committer date
    p = subprocess.run(["git", "-C", str(repo), "log", "main", "--first-parent", "--diff-merges=first-parent", f"--since={since}", "--numstat", "--format=" + fmt], capture_output=True, text=True, errors="replace", timeout=600, check=False)
    if p.returncode != 0: return
    for rec in p.stdout.split(rs)[1:]:
        head, _, stat = rec.partition(us + "END"); f = head.split(us)
        if len(f) < 5: continue
        adate, author, body = f[1], f[2], us.join(f[4:])
        day = dt.datetime.fromisoformat(adate).astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
        if day < since_day: continue
        lane, model = de.attribution_of_coauthors(cs.coauthors(body))
        if not lane: lane, model = de.attribution_of_text(author)
        lane, model = lane or "Unattributed", model or ""
        files, add = 0, {c: 0 for c in cs.CATS}
        for l in stat.strip().splitlines():
            x = l.split("\t")
            if len(x) != 3: continue
            files += 1
            if not x[0].isdigit(): continue   # binary: counted as a file, no lines
            add[cs.category(x[2])] += int(x[0])
        a = acc[(day, lane, model)]
        a["commits_landed"] = a.get("commits_landed", 0) + 1
        a["code_added"] = a.get("code_added", 0) + de.code_lines({"files": files, "added_src": add["src"], "added_test": add["test"]})

def rollup_day(since_day=None, con=None, db=None):
    """Rebuild swarm_day from since_day (default telemetry.study_from, else the first job) on: the token-usage study's daily numbers per lane and model (see the module doc above)."""
    de, bi, cs = _study()
    db = str(db or _T["OCDB"])
    own = con is None
    con = con or _T["connect"]()
    try:
        since_day = since_day or _settings.get("telemetry.study_from") or con.execute("SELECT substr(min(ended),1,10) FROM jobs").fetchone()[0] or "1970-01-01"
        acc = collections.defaultdict(dict)
        _study_tokens(acc, db, since_day, de, bi); _study_landed(acc, since_day, _T["ROOT"], de, cs)
        for day, lane, model, n in con.execute("SELECT substr(ended,1,10), lane, model, count(*) FROM jobs WHERE landed=1 AND substr(ended,1,10)>=? GROUP BY 1,2,3", (since_day,)).fetchall():
            a = acc[(day, de.RUN_LANE.get(lane, lane), de.model_of_id(model))]; a["jobs_landed"] = a.get("jobs_landed", 0) + n
        con.execute("DELETE FROM swarm_day WHERE day>=?", (since_day,))
        cols = ("sessions", "tokens_in", "tokens_out", "tokens_reasoning", "tokens_cache_read", "tokens_cache_write", "tokens_total", "cost_usd", "commits_landed", "code_added", "jobs_landed")
        con.executemany("INSERT INTO swarm_day VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [(d, l, m, *(a.get(c) for c in cols)) for (d, l, m), a in sorted(acc.items())])
        n = con.execute("SELECT count(*) FROM swarm_day WHERE day>=?", (since_day,)).fetchone()[0]
        if own: con.commit()
        return n
    finally:
        if own: con.close()
BACKFILL_COLS = ("provider_key", "model_key", "model_res", "effort", "plan_name", "tok_in_fresh", "tok_cache_read", "tok_cache_combined", "tok_output", "gen_s", "tokens_in", "tokens_out", "cost_usd", "success", "wait_s", "base_sha", "head_sha", "git_repo", "session_ids", "attempt_no", "brief_id", "ask_id")

def _attempt_has_tokens(job, lane, st, t, root=None):
    """True when a token-only attempt's own log carries box-tokens inside its window or an OpenCode 2 usage log."""
    root = pathlib.Path(root or _T["ROOT"])
    if _tp.box_line(job, lane, st, t, log=False, root=root): return True
    try: text = (root / "out" / f"{job}.{lane}.log").read_text(errors="replace")
    except OSError: return False
    return bool(_tp.oc2_usage(text))


def _nulls(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    n = con.execute("SELECT count(*) FROM jobs").fetchone()[0]
    return n, {c: con.execute(f"SELECT count(*) FROM jobs WHERE {c} IS NULL").fetchone()[0] if c in have else n for c in BACKFILL_COLS}

def rebuild_claude_usage(root=None, db=None, since="2026-12-14"):
    """Rebuild claude_usage, claude_usage_proj and claude_usage_proj_sess since `since` (UTC day) from every transcript that holds
    messages of those days (closed, old and subagent sessions included, each message id counted once). Rows before since stay."""
    old = _T["ROOT"]
    _T["ROOT"] = pathlib.Path(root or old)
    path = pathlib.Path(db) if db else _T["db_path"](_T["ROOT"])
    try:
        con = _T["connect"](path=path)
        try:
            recs = [r for r in _tp._claude_records(max_age_d=100000) if r["day"] >= since]
            cu_cols = ("day", "model", "messages", "tokens_in", "tokens_out", "cache_read", "cache_write", "cost_usd")
            rows = _tp.claude_usage(records=recs)
            con.execute("DELETE FROM claude_usage WHERE day>=?", (since,))
            con.executemany("INSERT OR REPLACE INTO claude_usage VALUES (?,?,?,?,?,?,?,?)", [tuple(u[c] for c in cu_cols) for u in rows])
            prows, psess = _tp.claude_usage_proj(records=recs)
            cp_cols = ("day", "project", *cu_cols[1:])
            con.execute("DELETE FROM claude_usage_proj WHERE day>=?", (since,))
            con.executemany("INSERT OR REPLACE INTO claude_usage_proj VALUES (?,?,?,?,?,?,?,?,?)", [tuple(r[c] for c in cp_cols) for r in prows])
            con.execute("DELETE FROM claude_usage_proj_sess WHERE day>=?", (since,))
            con.executemany("INSERT OR REPLACE INTO claude_usage_proj_sess VALUES (?,?,?)", [(k[0], k[1], v) for k, v in sorted(psess.items())])
            con.commit()
            return dict(rows=len(rows), proj_rows=len(prows), since=since)
        finally:
            con.close()
    finally:
        _T["ROOT"] = old


def backfill(dry=False, root=None, db=None, ocdb=None, lanes=None, now=None):
    """Exact keys only, NULL-only, tagged in prov; root is the swarm dir, db the telemetry db; dry works on an in-memory copy and writes nothing."""
    old = _T["ROOT"]
    _T["ROOT"] = pathlib.Path(root or old)
    path = pathlib.Path(db) if db else _T["db_path"](_T["ROOT"])
    t0, now = _time.monotonic(), now or dt.datetime.now(dt.timezone.utc)
    con = None
    try:
        lanes = _T["_cfg_lanes"]() if lanes is None else lanes
        if dry:   # a copy in memory; with no db yet it starts empty, and the schema is made in the copy
            con = sqlite3.connect(":memory:")
            if path.exists():
                src = sqlite3.connect(f"file:{path}?mode=ro", uri=True); src.backup(con); src.close()
            con.create_aggregate("median", 1, _Median); migrate(con, T=_T)
        else:
            con = _T["connect"](path=path)
        n_before, before = _nulls(con)
        changes = con.total_changes
        rep = dict(dry_run=dry, **_backfill(con, lanes, now, str(ocdb or _T["OCDB"])))
        rep["trace_filled"] = _fill_trace(con, now, days=400)
        rep["lands_ts_filled"] = _T["lands_backfill_ts"](con, root=_T["ROOT"])
        rep["after_lands_filled"] = fill_after_lands(con, _T["ROOT"])
        rep["rows_changed"] = con.total_changes - changes
        n_after, after = _nulls(con)
        con.commit()
        rep.update(rows=(n_before, n_after), nulls={c: (before[c], after[c]) for c in BACKFILL_COLS}, seconds=round(_time.monotonic() - t0, 1))
        return rep
    finally:
        if con: con.close()
        _T["ROOT"] = old
def _backfill(con, lanes, now, ocdb):
    root = _T["ROOT"]
    unknown, events, counts, nxts = [], {}, collections.Counter(), {}
    _T["hamster_fill"](con)
    for job, lane, _own, st, t, e, det, dur, sn, nxt in _terminals(status_events(now, 24 * 400, unknown)):
        nxts[job, lane, _tp.iso(t)] = nxt
        events.setdefault((job, lane), []).append((t, st, e, det, dur, sn))
    counts["undated_status_pairs"] = len(set(unknown))
    dated = {(t, lane, job) for t, lane, job, *_ in status_events(now, 24 * 400, dated_only=True)}
    for (job, lane), evs in events.items():
        rows = con.execute("SELECT id, ended, success FROM jobs WHERE job=? AND lane=?", (job, lane)).fetchall()
        have = [(r, _epoch(r[1]).timestamp()) for r in rows if r[1]]
        newest = max((x for _r, x in have), default=0)
        taken, matched = set(), set()   # one row per STATUS end, nearest first: a retry 2 minutes later is its own attempt
        for _d, i, rid in sorted((abs(x - ev[0].timestamp()), i, r[0]) for i, ev in enumerate(evs) for r, x in have if abs(x - ev[0].timestamp()) <= 120):
            if i not in matched and rid not in taken: matched.add(i); taken.add(rid)
        for i, (t, st, e, det, dur, sn) in enumerate(evs):
            near = [r for r, x in have if abs(x - t.timestamp()) <= 120]
            if i in matched or near and ((t, lane, job) not in dated or st == t):   # no start of its own: an echo
                for r in near:
                    if r[2] is None: counts["success_filled"] += bool(enrich(con, r[0], dict(success=outcome(job, lane, e, det, t, st, sn)["success"]), "status backfill"))
            elif not rows or t.timestamp() < newest:
                if e in _TOKEN_ONLY_EVENTS and not _attempt_has_tokens(job, lane, st, t): continue
                # restore every missing attempt, including a whole lineage with no rows and undated STATUS rows dated by their out log
                L = lanes.get(lane) or {}; ts = _tp.iso(t); sid = f"{job}|{lane}|{ts}"; o = outcome(job, lane, e, det, t, st, sn)
                if _replay_brief(job) is not None and (ra := _replay_ask(con, root, job)): o["ask_id"] = ra
                counts["attempts_inserted"] += insert_job(con, sid, job, lane, L, _model_of(det, L), o, st, t, dur,
                                                          prov=json.dumps({"provider_key": "inferred", "row": "status backfill"}))
                have.append(((sid, ts, o["success"]), t.timestamp()))
    _T["box_fill"](con, now)
    for rid, queued, ended, dur, raw_prov in con.execute("SELECT id, queued, ended, dur_s, prov FROM jobs WHERE started=ended AND dur_s>0").fetchall():
        st = _epoch(ended) - dt.timedelta(seconds=dur)
        if _tp.iso(st) == ended: continue
        prov = json.loads(raw_prov or "{}"); prov.update(started="ended-dur_s", wait_s="ended-dur_s")
        con.execute("UPDATE jobs SET started=?, wait_s=?, prov=? WHERE id=?", (_tp.iso(st), _valid_wait(st, _epoch(queued) if queued else None), json.dumps(prov), rid))
        counts["started_repaired"] += 1
    # sessions: work/<job> directory and start time; then box logs and Claude transcripts
    try: sess = _T["read_sessions"](ocdb, 0)
    except (sqlite3.Error, OSError): sess = {}; counts["opencode_db_unreadable"] = 1
    claimed, matches = _claimed(con), collections.Counter()
    rows = con.execute("""SELECT id, job, lane, started, ended, session_ids, base_sha,
        (tokens_in IS NULL OR tokens_out IS NULL OR tok_in_fresh IS NULL OR tok_output IS NULL OR tok_cache_read IS NULL OR tok_cache_write IS NULL OR model_res IS NULL OR cost_usd IS NULL OR cost_source IS NULL OR usage_note IS NULL)
        FROM jobs WHERE started IS NOT NULL AND ended IS NOT NULL ORDER BY started, rowid""").fetchall()
    need_claude = {rid: (job, lane, started, ended) for rid, job, lane, started, ended, _sids, _base, miss in rows if miss and _tp.claude_lane(lanes.get(lane))}
    cl_rows = {}
    if need_claude:
        keys = sorted({k for job, _lane, _st, _en in need_claude.values() for k in (job.lower(), _tp._base(job).lower()) if k})
        oldest = min(_epoch(ended).timestamp() for _job, _lane, _started, ended in need_claude.values())
        recs = _tp._claude_records(max_age_d=max(_tp.CLAUDE_MAX_AGE_D, (_time.time() - oldest) / 86400 + 1), keys=keys)
        cl_rows = {rid: cl for rid, (job, lane, started, ended) in need_claude.items() if (cl := _tp.claude_job_records(recs, job, _epoch(started), _epoch(ended)))}
    for rid, job, lane, started, ended, sids, base, _miss in rows:
        st, en = _epoch(started), _epoch(ended)
        mm = _match_sessions(sess, job, lane, st, en, nxt=nxts.get((job, lane, ended)))
        matches.update(s[0] for s in mm)
        mm = [s for s in mm if s[0] not in claimed] if not sids else []   # a row that already has session ids still misses other columns: never skip it
        sv, d, _tps, bv, srec, rv = _collect_sources(job, lane, st, en, mm, ocdb, 0, claimed, require_line=True)
        oc = _tp.oc2_log(job, lane, root=_T["ROOT"]) if not mm and not d else None
        if oc: bv = _merge_vals(bv, _tp.oc2_vals(oc)); bv.update(tokens_in=oc["inp"] or None, tokens_out=(oc["out"] + oc["reason"]) or None)
        if mm: sv.update(tokens_in=sum(s[2] for s in mm) or None, tokens_out=sum(s[3] for s in mm) or None)
        if d: bv.update(tokens_in=d["in"] or None, tokens_out=d["out"] or None)   # cache never joins here: that rule stays with ingest
        cv = _tp.claude_job_vals(cl_rows[rid], lanes.get(lane) or {}) if cl_rows.get(rid) else {}
        brief = _T["brief_text_at"](_T["ROOT"], job) or ""
        cm = re.match(r"cwd:\s*(\S+)", brief)
        tv = _tool_vals(con, job, lane, (lanes.get(lane) or {}).get("tool"), lanes.get(lane), st, en,
                        cwd=(srec or {}).get("cwd") or (cm[1] if cm else None), head=base or (srec or {}).get("base_sha"))
        for ck, vals, src in (("rows_from_sessions", sv, "session backfill"), ("rows_from_box_logs", bv, "box log backfill"), ("rows_from_claude", cv, "claude backfill"), ("rows_from_settings", rv, "settings backfill"), ("rows_from_tool_log", tv, "tool log backfill")):
            counts[ck] += bool(vals and enrich(con, rid, vals, src))
    counts["sessions_matching_two_rows"] = sum(v > 1 for v in matches.values())
    counts["repriced"] = _finalize_jobs(con, lanes, now, legacy=True)
    counts["rows_without_tokens"] = con.execute("SELECT count(*) FROM jobs WHERE tokens_in IS NULL AND tokens_out IS NULL").fetchone()[0]
    return dict(counts)

def _finalize_jobs(con, lanes, now, legacy=False):
    _T["sync_lanes"](con, lanes, now); fill(con, lanes); number_attempts(con)
    if legacy: _T["_legacy_lands"](con, now)
    return _T["backfill_costs"](con, lanes)

def enrich(con, rid, vals, src=None):
    """NULL-only fill of one jobs row; src names where a value not captured live came from (kept in prov)."""
    vals = {k: v for k, v in vals.items() if v is not None}
    if not vals: return 0
    cur = con.execute(f"SELECT prov, {', '.join(vals)} FROM jobs WHERE id=?", (rid,)).fetchone()
    if cur is None: return 0
    new = {k: vals[k] for k, old in zip(vals, cur[1:]) if old is None}
    if "tokens_est" in new:
        have = con.execute("SELECT tokens_in IS NOT NULL, tokens_out IS NOT NULL FROM jobs WHERE id=?", (rid,)).fetchone()
        if (have and (have[0] or have[1])) or vals.get("tokens_in") is not None or vals.get("tokens_out") is not None:
            new.pop("tokens_est")   # an estimate never shares a row with measured token totals
            note = new.get("usage_note")
            if isinstance(note, str) and note.startswith("estimated:"): new.pop("usage_note")
    if not new: return 0
    prov = json.loads(cur[0] or "{}")
    if src: prov.update({k: src for k in new})
    con.execute(f"UPDATE jobs SET {', '.join(k + '=?' for k in new)}, prov=? WHERE id=?", (*new.values(), json.dumps(prov) if prov else None, rid))
    if new.get("model_res") and _tv.model_key(new["model_res"]) != "alias:auto":
        con.execute("UPDATE jobs SET model_key=? WHERE id=?", (_tv.model_key(new["model_res"]), rid))
    return len(new)

def fill(con, lanes, ids=None, rec=None, live=False):
    """Lineage, provider, plan and settings columns for rows without a provider_key (or the given ids)."""
    params = ids or tuple(k for k, v in lanes.items() if v.get("billing")); qs = ",".join("?" * len(params))
    where = f"j.id IN ({qs})" if ids else f"j.provider_key IS NULL OR (j.billing IS NULL AND j.lane IN ({qs}))"
    rows = con.execute("SELECT j.id, j.job, j.lane, j.provider, j.model, j.ended, s.model_eff, s.variant, s.speed, s.boost, s.where_run, s.id FROM jobs j LEFT JOIN job_settings s ON s.id=j.id WHERE " + where, params).fetchall()
    for rid, job, lane, prov, model, ended, meff, variant, spd, boost, where, has_s in rows:
        r, L0, h = rec or {}, lanes.get(lane) or {}, _T["lane_at"](con, lane, ended)
        g, hg, L, known = r.get, h.get, L0, bool(rec) or has_s is not None or live
        meff, variant, spd, where = g("model_eff") or meff, g("variant") or variant, g("speed") or spd, g("where_run") or where
        req = meff or model or (L.get("model") if live else L0.get("model"))
        pk = g("provider_key") or hg("provider_key") or _tv.provider_of(lane, L, prov)
        billing, usd = g("billing") or hg("billing") or L.get("billing"), g("plan_usd") or hg("plan_usd")
        think = _T["thinking_level"](L, variant, req, hg("tool") or L.get("tool")) if known else None
        fast_v = g("fast") if g("fast") is not None else int("fast" in (spd, variant) or str(req or "").endswith("-fast")) if known else None
        boost_v = g("boost") if rec else boost if boost is not None else (0 if live else None)
        vals = dict(brief_id=_tp._base(job), provider_key=pk, route=g("route") or hg("route"), billing=billing, plan_usd=usd, plan_name=g("plan_name") or _T["plan_name"](pk, billing, usd, hg("plan_period")), model_req=req, model_key=_tv.model_key(req), effort=g("effort") or think, fast=fast_v, boost=boost_v, where_run={"local": "host", "agent37": "box"}.get(where, where), **{k: g(k) for k in _SETTINGS_COLS})
        enrich(con, rid, vals, None if live and rec else "config" if live else "inferred")
    return len(rows)

def number_attempts(con):
    n = collections.Counter(); up = []
    for rid, brief, old in con.execute("SELECT id, brief_id, attempt_no FROM jobs WHERE brief_id IS NOT NULL ORDER BY brief_id, ended, rowid").fetchall():
        n[brief] += 1
        if old != n[brief]: up.append((n[brief], rid))
    con.executemany("UPDATE jobs SET attempt_no=? WHERE id=?", up)

def _seed_plan_hist(con, lanes, now):
    """Seed the pre-schema-2 plan table into lane_hist before sync_lanes, so old plan prices stay in force for their dates."""
    for lane, usd, period, source, ts in con.execute("SELECT lane, plan_usd, period, source, ts FROM plan ORDER BY ts, lane, plan_usd").fetchall():
        if not lane or not usd or not period: continue
        m = _T["lane_meta"](lane, lanes.get(lane) or {})
        con.execute("INSERT OR IGNORE INTO lane_hist (lane, ts, provider_key, route, billing, model, plan_usd, plan_period, tool, active, source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (lane, ts or "1970-01-01T00:00Z", m["provider_key"], m["route"], "plan", m["model"], float(usd), period, m["tool"], m["active"], source or "plan"))

def _repair_undated(con, now):
    """Replace jobs rows old ingest dated by guessed clock age for undated STATUS: re-derive from out log mtime where it exists, keep the row when the log is gone, and leave a duplicate old row alone: the repair never deletes a job row."""
    raw, sr = [l.split("\t") for l in _read_status().splitlines()], _T["sr"]
    if not raw: return
    raw = [r + [""] * (7 - len(r)) for r in raw if len(r) > 3 and (sr.ts_epoch(r[0]) is not None or sr.ts_minute(r[0]) is not None) and r[1] not in ("host", "go")]
    try: ages = _history.ages(raw, now)
    except Exception: ages = []
    t0, repairs = now.replace(second=0, microsecond=0), []
    for r, age in zip(raw, ages):
        ep, _md, cells = sr.row_stamp(r)
        job = cells[2] if len(cells) > 2 else ""
        if ep is not None or not job or job == "-": continue
        lane = cells[1]
        old_id = f"{job}|{lane}|{_tp.iso(t0 - dt.timedelta(minutes=age))}"
        lep = _log_ts(job, lane)
        new_id = f"{job}|{lane}|{_tp.iso(dt.datetime.fromtimestamp(lep, dt.timezone.utc))}" if lep else None
        if new_id != old_id and new_id:
            old_exists = con.execute("SELECT 1 FROM jobs WHERE id=?", (old_id,)).fetchone()
            new_exists = con.execute("SELECT 1 FROM jobs WHERE id=?", (new_id,)).fetchone()
            if old_exists and not new_exists: repairs.append((new_id, old_id))
    for new_id, old_id in repairs:
        con.execute("UPDATE jobs SET id=? WHERE id=?", (new_id, old_id))   # preserve rows older than a 72 h ingest window
        con.execute("UPDATE OR IGNORE job_settings SET id=? WHERE id=?", (new_id, old_id))
        con.execute("UPDATE OR IGNORE job_submitters SET id=? WHERE id=?", (new_id, old_id))

def _dedupe_failures(con):
    """One-off collapse of existing twin failures rows: same job, lane and cause within 3 minutes, newest kept."""
    by = {}
    for rowid, job, lane, cause, ts in con.execute("SELECT rowid, job, lane, cause, ts FROM failures").fetchall():
        try: epts = _epoch(ts).timestamp()
        except (TypeError, ValueError): epts = 0
        by.setdefault((job, lane, cause), []).append((epts, rowid))
    drop = []
    for grp in by.values():
        grp.sort(reverse=True)
        kept = []
        for epts, rowid in grp:
            if any(abs(epts - k) <= 180 for k in kept): drop.append(rowid)
            else: kept.append(epts)
    for i in range(0, len(drop), 500):
        chunk = drop[i:i + 500]; q = ",".join("?" * len(chunk))
        con.execute(f"DELETE FROM failures WHERE rowid IN ({q})", chunk)

def _claimed(con):
    return {s for (x,) in con.execute("SELECT session_ids FROM jobs WHERE session_ids IS NOT NULL") for s in x.split(",")}

def read_sessions(db, since_ms):
    """{work dir name, and full path: [(id, created_s, tokens_in, output+reasoning, cost, detail)]} from opencode.db (read-only); detail = token split, model, effort; router aliases use the replied model."""
    out = {}
    oc = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        have = {r[1] for r in oc.execute("PRAGMA table_info(session)")}
        extra = ",".join(c if c in have else "NULL" for c in ("tokens_cache_read", "tokens_cache_write", "model"))
        def routed(sid):   # the model a router alias resolved to, from the session's last assistant message
            try: r = oc.execute("SELECT json_extract(data,'$.providerID'), json_extract(data,'$.modelID') FROM message WHERE session_id=? AND json_extract(data,'$.role')='assistant' AND coalesce(json_extract(data,'$.modelID'),'auto')!='auto' ORDER BY time_created DESC LIMIT 1", (sid,)).fetchone()
            except sqlite3.Error: r = None
            return dict(providerID=r[0], id=r[1]) if r else {}
        for sid, d, tc, a, b, r, c, cr, cw, model in oc.execute(f"SELECT id, directory, time_created, tokens_input, tokens_output, tokens_reasoning, cost, {extra} FROM session WHERE time_created>=?", (since_ms,)):
            try: m = json.loads(model or "{}")
            except ValueError: m = {}
            if m.get("id") == "auto": m = {**m, "id": None, **routed(sid)}   # a router alias is not a reported model
            mid = m.get("id")
            det = dict(tok_in_fresh=a, tok_output=b, tok_reasoning=r, tok_cache_read=cr, tok_cache_write=cw, model_res=f"{m.get('providerID')}/{mid}" if mid else None, variant=m.get("variant"))
            for key in {pathlib.Path(d).name, d}: out.setdefault(key, []).append((sid, tc / 1000, a or 0, (b or 0) + (r or 0), c, det))
    finally: oc.close()
    return out

def _merge_vals(*ds):
    """First non-None value wins per column, so a partial source never hides a fuller one (session > box > Claude > tool line)."""
    out = {}
    for d in ds:
        for k, v in (d or {}).items():
            if v is not None and out.get(k) is None: out[k] = v
    return out

def _log_ts(job, lane):
    """Epoch end time from the job's out/<job>.<lane>.log (then out/<job>.log) mtime, or None when no log exists."""
    for n in (f"{job}.{lane}.log", f"{job}.log"):
        try: return (_T["ROOT"] / "out" / n).stat().st_mtime
        except OSError: pass
    return None

_REPORT_PATCH_EXT = (".md", ".markdown", ".txt", ".rst", ".org", ".text")

def _report_patch_text(root, job):
    """Added lines of report files in out/<job>.patch: the job's committed report, where some reviewers leave their only verdict."""
    try: lines = (pathlib.Path(root or _T["ROOT"]) / "out" / f"{job}.patch").read_text(errors="replace").splitlines()
    except OSError: return ""
    out, keep = [], False
    for ln in lines:
        if ln.startswith("diff --git "):
            keep = False; continue
        if ln.startswith("+++ "):
            name = ln[4:].strip()
            if name.startswith("b/"): name = name[2:]
            keep = name.lower().endswith(_REPORT_PATCH_EXT)
        elif keep and ln.startswith("+") and not ln.startswith("+++"):
            out.append(ln[1:])
    return "\n".join(out)

def _log_text(root, job, lane, filename=None):
    root = pathlib.Path(root or _T["ROOT"])
    ps = ([root / "out" / filename] if filename and not str(filename).startswith("-") else []) + [root / "out" / f"{job}.{lane}.log"]
    for p in ps:
        try: return _tp.oc2_plain(p.read_text(errors="replace"))
        except OSError: pass
    return ""

def report_present(root, job, text, cwd=None):
    """True when the brief's named output/report file exists in the job worktree, live cwd or collected sandbox files."""
    name = _T["report_name"](text)
    if not name: return False
    root = pathlib.Path(root or _T["ROOT"]); np = pathlib.Path(name)
    cands = [np] if np.is_absolute() else [root / "work" / job / name, root / "out" / f"{job}.files" / name] + ([pathlib.Path(cwd) / name] if cwd else [])
    return any(p.exists() for p in cands)

def _ask_row_written(job, lane, det, st, root):
    """(start, changed) for a legacy ask- job row: its recorded run start and whether it committed anything."""
    if not (job or "").startswith("ask-"): return None, ()
    try:
        rec = _tp.settings_of(job, lane, st, root=root) or {}
    except Exception:
        rec = {}
    start = rec.get("started")
    if start is None:
        start = st.timestamp() if hasattr(st, "timestamp") else st
    changed = ("commit",) if _changed(det) or (rec.get("base_sha") and rec.get("head_sha") and rec["base_sha"] != rec["head_sha"]) else ()
    return start, changed

def ok_noop_row(job, text, cwd=None, log_text="", start=None, changed=()):
    """Legacy 'ok no-change' row: a build brief, or a brief naming a report file that did not appear, is a lane no-op; residue-*/rnl-* with complete rulings is done."""
    if _noop_ok(job, text, log_text): return False
    if _config.ask_report_written(job, cwd or "", start, changed): return False
    if _T["report_name"](text): return not report_present(_T["ROOT"], job, text, cwd)
    return _T["brief_type"](job, text) == "build"
