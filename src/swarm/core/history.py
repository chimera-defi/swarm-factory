"""Canonical STATUS.tsv reader/writer and its time and drop-reason helpers."""
from __future__ import annotations

import calendar
import datetime as dt
import collections
import fcntl
import hashlib
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

from . import brief as _brief, settings
from . import config as _config
from .config import OPTIONAL_KEYS
from .landing import state as landing_state
from .paths import json_load
from .state import NOT_CODE as _NOT_CODE

OLD_TS = re.compile(r"^(\d{1,2}):(\d{2})Z$")
ISO_TS = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?Z?$")
PREFIX_TS = re.compile(r"^(\d{2})-(\d{2}) (\d{2}):(\d{2})Z$")
EPOCH_TS = re.compile(r"^\d{9,}(?:\.\d+)?$")


@dataclass
class Row:
    """One STATUS.tsv line, columns named; `raw` keeps the original text."""
    ts: str = ""
    job_id: str = ""
    lane: str = ""
    status: str = ""
    detail: str = ""
    raw: str = ""
    cells: list[str] = field(default_factory=list)


def _is_clock(cell):
    """True for any of the ledger's timestamp shapes (used for the leading cell)."""
    if not cell[:1].isdigit(): return False
    rx = OLD_TS if len(cell) <= 8 and cell.endswith("Z") and ":" in cell else PREFIX_TS if len(cell) == 12 and cell[2:3] == "-" and cell[11:] == "Z" else ISO_TS if len(cell) > 15 and cell[4:5] == "-" else EPOCH_TS
    return bool(rx.match(cell))


def _is_stamp(cell):
    """True only for an exact trailing stamp: a full ISO stamp or an epoch."""
    return bool((ISO_TS if len(cell) > 15 and cell[4:5] == "-" and cell[10:11] in ("T", " ") else EPOCH_TS).match(cell)) if cell[:1].isdigit() else False


def epoch(text) -> float | None:
    """Epoch seconds for an ISO stamp or epoch number, else None."""
    if isinstance(text, (int, float)):
        return float(text)
    t = (text or "").strip()
    if EPOCH_TS.match(t):
        try: return float(t)
        except ValueError: return None
    m = ISO_TS.match(t)
    if not m: return None
    y, mo, d, h, mi = (int(m.group(i)) for i in range(1, 6))
    try: return float(calendar.timegm((y, mo, d, h, mi, int(m.group(6) or 0))))
    except (ValueError, OverflowError): return None


def parse_line(line: str) -> Row | None:
    """Parse one STATUS.tsv line; None for blank or torn rows."""
    if line is None: return None
    raw = line.rstrip("\n")
    if not raw.strip(): return None
    cells, ts = raw.split("\t"), ""
    for i in range(len(cells) - 1, 0, -1):
        if _is_stamp(cells[i]): ts = cells.pop(i); break
    if cells and _is_clock(cells[0]):
        if not ts: ts = cells[0]
        del cells[0]
    elif ts: del cells[0]
    elif cells: ts = cells[0]; del cells[0]
    if len(cells) < 3: return None
    lane, job_id, status = cells[:3]
    return Row(ts=ts, job_id=job_id, lane=lane, status=status, detail="\t".join(cells[3:]),
               raw=raw, cells=[ts, lane, job_id, status, *cells[3:]])


# A line's text never goes stale, so after an append only new lines are read; the tick asks status_rows over 100 times with 48,000 rows.
_LINES: dict[str, Row | None] = {}
_LOCK = threading.Lock()
_CACHE: dict[str, dict] = {}; _FOLDS: dict[str, dict] = {}   # per ledger: sig, off (past the last newline), digest of the consumed prefix, val, torn

def _advance(path, seen_map, fresh, fold):
    try: fh = open(path, "rb")
    except OSError: seen_map.pop(str(path), None); return fresh(), ""
    with fh:
        st = os.fstat(fh.fileno()); sig = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        s = seen_map.setdefault(str(path), dict(sig=None, off=0, digest=b"", val=None, torn=""))
        if s["sig"] == sig: return s["val"], s["torn"]
        data = fh.read()
    old, old_off = s["sig"], s["off"]; digest = lambda b: hashlib.blake2b(b, digest_size=16).digest()
    grow = old is not None and sig[0] == old[0] and sig[3] > old[3] and sig[1] >= old[1] and old_off <= len(data) and digest(data[:old_off]) == s["digest"]
    start, val = (old_off, s["val"]) if grow else (0, fresh()); end = data.rfind(b"\n") + 1
    fold(val, data[start:end].decode("utf-8", errors="replace"))
    s.update(sig=sig, off=end, digest=digest(data[:end]), val=val, torn=data[end:].decode("utf-8", errors="replace")); return val, s["torn"]


def _fold_rows(acc, text): acc.extend(r for r in map(_line, text.splitlines()) if r is not None)


def _line(text):
    if (row := _LINES.get(text, False)) is False:
        if len(_LINES) > 200_000: _LINES.clear()
        row = _LINES[text] = parse_line(text)
    return row


def rows(path, since=None) -> list[Row]:
    """Parsed rows, read incrementally; since drops dated rows older than it."""
    with _LOCK: val, torn = _advance(path, _CACHE, list, _fold_rows); parsed = list(val); _fold_rows(parsed, torn)
    cutoff = epoch(since)
    if cutoff is None: return parsed
    return [r for r in parsed if (e := epoch(r.ts)) is None or e >= cutoff]


def raw_cells(path) -> list[list[str]]:
    """Every row's columns as written, for readers that place old undated rows themselves."""
    return [r.raw.split("\t") for r in rows(path)]


def latest_by_id(path) -> dict[str, Row]:
    """{job_id: last row} for the whole ledger."""
    return {r.job_id: r for r in rows(path)}


def latest_for_ids(path, ids) -> dict[str, Row]:
    """{job_id: last row} for the given ids, scanning the ledger from the tail until each is found."""
    want, out = set(ids), {}
    if not want: return out
    for line in _lines_rev(path):
        if not any(w in line for w in want): continue
        row = _line(line)
        if row is not None and row.job_id in want and row.job_id not in out:
            out[row.job_id] = row
            if len(out) == len(want): break
    return out


def _fold_states(out, text):
    """Fold ledger text into {(job_id, lane): status}, with universal newlines as before."""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        cells = line.split("\t") if line.strip() else []
        if cells and _is_stamp(cells[-1]): cells.pop()
        if cells and _is_clock(cells[0]): cells.pop(0)
        if len(cells) < 3 or "-" in cells[:2]: continue
        k = (cells[1], cells[0])
        if cells[2] == "start" or out.get(k) not in ("ok", "reviewed"): out[k] = cells[2]


def state_map(path):
    """{(job_id, lane): status} for the whole ledger, folded incrementally: final status per (job, lane)."""
    with _LOCK: val, torn = _advance(path, _FOLDS, dict, _fold_states); out = dict(val); _fold_states(out, torn); return out


def _cell(value):
    """One column value: tabs, newlines and carriage returns never survive."""
    return re.sub(r"[\t\r\n]+", " ", str(value)).strip()


def append(path, ts, job_id, lane, status, detail, *more) -> str:
    """Append one sanitized row (more: extra columns) under an exclusive lock; returns the line."""
    line = "\t".join(_cell(x) for x in (ts, lane, job_id, status, detail, *more))
    parent = os.path.dirname(os.path.abspath(path))
    if parent: os.makedirs(parent, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try: fh.write(line + "\n"); fh.flush()
        finally: fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return line


def outcome(row: Row) -> str:
    """Normalize a status to ok | fail | stuck | start | reviewed | dropped | requeued | other."""
    s = (row.status or "").strip().lower()
    if s in ("ok", "reviewed", "start", "stuck"): return s
    if s.startswith("drop"): return "dropped"
    if s in ("requeued", "requeue", "stopped", "oom") or s.startswith("sandbox own-code error: requeued"): return "requeued"
    if s.startswith("fail") or s in ("noop", "no_work"): return "fail"
    return "other"


REQUEUE_KILL = re.compile(r"rc=-(9|15)\b")

def ts_stamp() -> str:
    """Full UTC date-time for a new STATUS row."""
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())

def ts_minute(text) -> int | None:
    """Minute of day for an old undated HH:MMZ row, else None."""
    m = OLD_TS.match(text or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None

def ts_epoch(text):
    """Epoch seconds of a dated STATUS timestamp (ISO, MM-DD or epoch), else None."""
    t = (text or "").strip()
    if m := PREFIX_TS.match(t):
        mo, d, h, mi = (int(m.group(i)) for i in range(1, 5))
        for y in (time.gmtime().tm_year, time.gmtime().tm_year - 1):
            try: ep = calendar.timegm((y, mo, d, h, mi, 0))
            except (ValueError, OverflowError): return None
            if ep <= time.time() + 3600: return ep
        return None
    return epoch(t)

def row_stamp(row):
    """(epoch, minute, cells): trailing ISO stamp, else ISO first cell, else HH:MMZ minute."""
    row = list(row)
    for i in range(len(row) - 1, 0, -1):
        if (ep := ts_epoch(row[i])) is not None: return ep, None, row[:i] + row[i + 1:]
    if not row: return None, None, row
    ep = ts_epoch(row[0])
    return ep, (None if ep is not None else ts_minute(row[0])), row

def report_outcome(row) -> str:
    """ok | stop | requeue | fail; graceful stops and rc=-9/-15 kills are not failures."""
    cells = row.cells if isinstance(row, Row) else row
    if len(cells) < 4: return ""
    state = cells[3]
    if state == "stopped" and len(cells) > 4 and str(cells[4]).startswith("cancelled:"): return ""
    if state in ("stopped", "requeued", "oom") or state.startswith("sandbox own-code error: requeued") or (state.startswith("fail") and REQUEUE_KILL.search(state)):
        return "requeue"
    if state in ("quota", "outage") or state.startswith("rate"): return "stop"
    return {"ok": "ok", "reviewed": "ok", "fail": "fail"}.get(outcome(Row(status=state)), "")


BY_RE = re.compile(r"(?im)^by[ \t]*:[ \t]*([\w.:-]+)")
SOURCE_RE = re.compile(r"(?im)^(?:source|submitter|from)[ \t]*:[ \t]*([\w.:-]+)")
def option_re(keys=None):
    """The header-line regex for a brief's optional keys, built from the one key list in core/config."""
    return re.compile(r"(?:" + "|".join(sorted(keys or OPTIONAL_KEYS)) + r")[ \t]*:")

OPTION_RE = option_re()

# What snapshot() and work_disk_line() need from modules this one may not import (landing, notify): the \`swarm\` script sets it.
HOOKS: dict = {}

VERDICT_LINE = "End with a final line: VERDICT: land | fix | drop, one reason, and the commands you ran.\n"
RV_ASK = ("First answer: was the asked thing done? Open any check a report cites and confirm it tests what is claimed. "
           "Read the diff and run the tests it touches. Run the changed behaviour on the broken case and name the command and its result; if nothing could be run, write \"untested\". If you commit code, run the whole suite via boxrun before land (targeted files local, never on this host). Fix real defects only (wrong logic, data loss, leaks); skip style and extra tests. "
          "If it claims to fix a bug, also run its new tests on the base code: when they pass there, show the bug on the base another way, or say drop: no bug shown. "
          "If the diff changes a check, limit or validator, run the old and the new version on the same generated grid of cases and explain every case whose answer changed. "
          "A missing report file is a note, not a reason to drop: the verdict is land (also when you fixed the defect here), fix (a defect you leave) or drop on the logic the diff shows, under 20 lines, naming branch and sha. "
          "Name any address, host, user or key file name the diff adds to code. "
          + VERDICT_LINE)
REQ_FLAG = "Note: this diff changes behaviour and leaves the requirements file untouched; name the row it needs. This is not a reason to refuse or drop. "


def _run_git(cwd, args, *, timeout=30, run=None, errors="strict"):
    """CompletedProcess of one read-only `git -C cwd ...`; `run` is injectable for slow/broken git tests."""
    runner = subprocess.run if run is None else run
    return runner(["git", "-C", str(cwd), *args], capture_output=True, text=True, errors=errors, stdin=subprocess.DEVNULL, timeout=timeout)


def requirements_stale(repo, base, ref, *, run_git=None, run=None, not_code=None, name=None):
    """True when base...ref changes code and not the requirements file (name, else landing.requirements_file), and the repo keeps one."""
    name = name or settings.get("landing.requirements_file")
    if not name: return False
    run_git, not_code = run_git or _run_git, not_code or _NOT_CODE
    def git(*a): return run_git(repo, a, timeout=10, run=run, errors="replace")
    try:
        files = git("diff", "--name-only", f"{base}...{ref}").stdout.splitlines()
        if name in files or not any(not not_code.search(f) for f in files): return False
        return any(git("cat-file", "-e", f"{r}:{name}").returncode == 0 for r in (ref, base, "main", "master"))
    except (OSError, subprocess.SubprocessError): return False


def requirements_flag(repo, base, ref, *, run_git=None, run=None, not_code=None):
    """REQ_FLAG when base...ref changes code and not the requirements file, else ''."""
    return REQ_FLAG if requirements_stale(repo, base, ref, run_git=run_git, run=run, not_code=not_code) else ""


def by_value(text):
    """The brief's raw by: header value ('tool:owner' or 'owner'), else ''."""
    m = BY_RE.search((text or "")[:500])
    return m[1].strip().lower() if m else ""


def owner_part(value):
    """The owner component of a by value: generator prefixes are tool names, the owner is the last colon part."""
    return (value or "").strip().lower().rsplit(":", 1)[-1].strip()


def brief_owner(tid="", text="", by=None):
    """Owner: by: first, then source:/submitter:/from:, then the legacy id prefix."""
    owner = owner_part(by if by is not None else by_value(text))
    if owner: return owner
    if m := SOURCE_RE.search((text or "")[:500]):
        if owner := owner_part(m[1]): return owner
    return m[1].lower() if (m := re.match(r"([A-Za-z][A-Za-z0-9_]*)-", tid or "")) else "unknown"


def with_by(text, value, *, option_re=None):
    """Insert or replace by: after lane: of a cwd:/lane: brief; malformed text unchanged."""
    rx, lines = option_re or OPTION_RE, (text or "").splitlines()
    if len(lines) < 2 or not lines[0].startswith("cwd:") or not lines[1].startswith("lane:"): return text
    rest, hdr, i = lines[2:], [], 0
    while i < len(rest) and rx.match(rest[i]):
        if not re.match(r"by[ \t]*:", rest[i], re.I): hdr.append(rest[i])
        i += 1
    return "\n".join(lines[:2] + [f"by: {(value or '').strip()}"] + hdr + rest[i:]) + ("\n" if (text or "").endswith("\n") else "")


def with_campaign(text, value):
    """Insert or replace campaign: (marked campaign_from: text) in the optional header block of a cwd:/lane: brief; malformed text unchanged."""
    lines = (text or "").splitlines()
    if len(lines) < 2 or not lines[0].startswith("cwd:") or not lines[1].startswith("lane:"): return text
    rest, hdr, i = lines[2:], [], 0
    while i < len(rest) and OPTION_RE.match(rest[i]):
        if not re.match(r"campaign(?:_from)?[ \t]*:", rest[i], re.I): hdr.append(rest[i])
        i += 1
    return "\n".join(lines[:2] + [f"campaign: {(value or '').strip()}", "campaign_from: text"] + hdr + rest[i:]) + ("\n" if (text or "").endswith("\n") else "")


def with_priority(text, value):
    """Insert or replace priority: after lane: of a cwd:/lane: brief; malformed text unchanged."""
    lines = (text or "").splitlines()
    if len(lines) < 2 or not lines[0].startswith("cwd:") or not lines[1].startswith("lane:"): return text
    rest, hdr, i = lines[2:], [], 0
    while i < len(rest) and OPTION_RE.match(rest[i]):
        if not re.match(r"(?:priority|pri)[ \t]*:", rest[i], re.I): hdr.append(rest[i])
        i += 1
    return "\n".join(lines[:2] + [f"priority: {value}"] + hdr + rest[i:]) + ("\n" if (text or "").endswith("\n") else "")


def current_session(run=None):
    """Calling crss session name: $CRSS_SESSION, else the tmux session name inside tmux, else ''."""
    if v := os.environ.get("CRSS_SESSION", "").strip():
        return v if re.fullmatch(r"[\w.:-]+", v) else ""
    if os.environ.get("TMUX"):
        try:
            r = (subprocess.run if run is None else run)(["tmux", "display-message", "-p", "#S"], capture_output=True, text=True, timeout=2)
            v = r.stdout.strip() if r.returncode == 0 else ""
            return v if re.fullmatch(r"[\w.:-]+", v) else ""
        except (OSError, subprocess.SubprocessError): pass
    return ""


def status_file(root):
    """Path of a state root's STATUS.tsv ledger (callers get the filename from here)."""
    return pathlib.Path(root) / "STATUS.tsv"


def _lines_rev(path, chunk=1 << 18):
    """Lines of a ledger from newest to oldest, read in tail chunks so a 2 h view never parses years of rows."""
    try: fh = open(path, "rb")
    except OSError: return
    with fh:
        fh.seek(0, os.SEEK_END); pos, carry = fh.tell(), b""
        while pos > 0:
            n = min(chunk, pos); pos -= n; fh.seek(pos)
            parts = (fh.read(n) + carry).split(b"\n")
            carry = parts[0] if pos > 0 else b""
            for raw in reversed(parts[1:] if pos > 0 else parts):
                if raw: yield raw.rstrip(b"\r").decode("utf-8", "replace")
        if carry:
            yield carry.rstrip(b"\r").decode("utf-8", "replace")


def newest_rows(root):
    """STATUS rows of four cells or more, newest first and read only as far as the caller goes."""
    return (row for line in _lines_rev(status_file(root)) if (row := _line(line)) is not None and row.raw.count("\t") >= 3)


def status_rows(root, hours=2, since_restart=False, at=None):
    """STATUS rows (lists) in the last hours; since_restart narrows to this service."""
    now = time.time() if at is None else at
    if since_restart:
        try:
            ts = subprocess.run(["systemctl", "--user", "show", settings.get("ops.service_unit"), "-p", "ActiveEnterTimestamp", "--timestamp=utc"], capture_output=True, text=True).stdout.strip().split("=", 1)[-1]
            ep = subprocess.run(["date", "-u", "-d", ts, "+%s"], capture_output=True, text=True).stdout.split()
            if ep: hours = min(hours, max(0.0, (now - int(ep[0])) / 3600))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError): pass
    cutoff, found, older = now - hours * 3600, [], 0
    for row in newest_rows(root):   # 200 rows an hour past the window is more than 11,000 rows
        ep = ts_epoch(row.ts)
        if ep is not None:
            older = older + 1 if ep < cutoff - 3600 else 0
            if older > 200: break
            if cutoff <= ep <= now + 60: found.append(row.raw.split("\t"))   # the line's own cells, a fresh list per caller
        elif hours > 24 and ts_minute(row.ts) is not None: found.append(row.raw.split("\t"))
    yield from reversed(found)


def running(rows, taken):
    """{lane: count}: taken briefs whose latest START row is in rows; a job waiting on a rate limit still holds its slot."""
    last = {r[2]: r for r in rows if len(r) > 3 and r[2] != "-"}
    return collections.Counter(last[s][1] for s in taken if s in last)


def once_per_run(rows):
    """rows without the second fail row a guard failure writes (its note, then the job's close); a new start counts again."""
    seen = set()
    for row in rows:
        if len(row) > 3:
            run, failed = (row[1], row[2]), row[3].startswith("fail")
            if row[3] == "start": seen = {k for k in seen if k[:2] != run}
            elif failed:
                if (*run, row[3]) in seen: continue
                seen.add((*run, row[3]))
        yield row


def counts(rows, lane):
    out = {"ok": 0, "stop": 0, "requeue": 0, "fail": 0}
    for row in once_per_run(rows):
        if len(row) > 3 and row[1] == lane and row[2] != "-":
            if kind := report_outcome(row): out[kind] += 1
    return out


def restart_ages(rows):
    """Ages in seconds of the jobs a service restart stopped (run.restart_row's age=Ns)."""
    return [int(m[1]) for r in rows if len(r) > 5 and r[3] == "stopped" and (m := re.search(r"\bage=(\d+)s\b", r[5]))]


def resumed_attempts(rows):
    """Count -cont start rows: a resumed attempt is derived from its brief id, never inferred from a stop, timeout or failure row."""
    return sum(1 for row in rows if len(row) > 3 and row[2] != "-" and row[2].endswith("-cont") and row[3] == "start")


def _lane_of(path):
    try:
        for line in pathlib.Path(path).read_text(errors="replace").splitlines()[:12]:
            if m := re.match(r"lane:[ \t]*(.*)", line): return m.group(1).strip() or "any"
    except OSError: pass
    return "any"


def _running(root, lanes):
    """{lane: count} of taken/ briefs by their latest STATUS row (any age), else the brief's lane header (mirrors swarm.running_by_lane)."""
    out, td = collections.Counter(), root / "taken"
    files = list(td.glob("*.md")) if td.is_dir() else []
    last = latest_for_ids(status_file(root), [p.stem for p in files])
    for p in files:
        row = last.get(p.stem)
        lane = row.lane if row and row.lane in lanes else ""
        lane = lane or _lane_of(p)
        if lane in lanes: out[lane] += 1
    return out


def snapshot(root, conf=None, now=None, hours=2, *, routing_load=None, ready_rows=None, train_line=None, git_text=None, notify_load=None):
    """One machine-readable swarm picture; a caller's own hook wins over HOOKS."""
    routing_load, ready_rows = routing_load or HOOKS.get("routing_load"), ready_rows or HOOKS.get("ready_rows")
    train_line, git_text, notify_load = train_line or HOOKS.get("train_line"), git_text or HOOKS.get("git_text"), notify_load or HOOKS.get("notify_load")
    root, now = pathlib.Path(root), time.time() if now is None else now
    if conf is None:
        try: conf = routing_load() if routing_load else {}
        except Exception: conf = {"lanes": {}}
    lanes, qd, by_lane = conf.get("lanes", {}), root / "queue", collections.Counter()
    if qd.is_dir():
        for p in qd.glob("*.md"): by_lane[_lane_of(p)] += 1
    rows, run = list(status_rows(root, hours, True, at=now)), _running(root, lanes)
    lane_out = {}
    for lane, v in lanes.items():
        c = counts(rows, lane); done = c["ok"] + c["fail"]
        lane_out[lane] = {"run": run[lane], "cap": v.get("cap", 0), **c, "ok_pct": (100 * c["ok"] // done) if done else 0}
    seen = notify_load(root / "nudged.json", {}) if notify_load else {}
    ready = []
    for f in (ready_rows(root) if ready_rows else []):
        if len(f) > 5 and f[5] == "READY":
            rec = seen.get(f[1]) if isinstance(seen, dict) else None
            at = (rec.get("at") if isinstance(rec, dict) else rec) or 0
            ready.append({"branch": f[1], "repo": f[0], "verdict": "|".join(f[3:5]), "nudged_h": int((now - at) / 3600) if at else None})
    stalled = []
    if qd.is_dir():
        for p in qd.glob("*.md"):
            lane, v = _lane_of(p), lanes.get(_lane_of(p))
            if not v: continue
            try: age = now - p.stat().st_mtime
            except OSError: continue
            if (v.get("cap", 0) or 0) > 0 and run[lane] < v.get("cap", 0) and age >= 600:
                stalled.append({"id": p.stem, "lane": lane, "age_min": int(age / 60)})
    stalled.sort(key=lambda x: (-x["age_min"], x["id"]))
    train = ""
    if train_line:
        try: train = train_line(root, len(ready))
        except Exception: pass
    g = git_text or (lambda *a, **k: "")
    return {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            "queue": {"total": sum(by_lane.values()), "by_lane": dict(by_lane)},
            "lanes": lane_out, "ready": ready, "ready_count": len(ready),
            "train": train, "stalled": stalled, "loose": _untraced_done(root, now),
            "git": {"head": g(root, "rev-parse", "--short", "HEAD"),
                    "dirty": len([l for l in g(root, "status", "--porcelain").splitlines() if l.strip()]),
                    "merges": g(root, "log", "--merges", "--oneline", "-5").splitlines()}}


def _untraced_done(root, now=None):
    """done/*.md from the last 24 h with no STATUS row: briefs moved by hand, not by swarm (mirrors swarm.untraced_done)."""
    logged = {r.job_id for r in rows(status_file(root))}
    cutoff, out = (time.time() if now is None else now) - 86400, []
    for p in (root / "done").glob("*.md"):
        try:
            if p.stat().st_mtime < cutoff or p.stem in logged or ".dropped-" in p.name: continue
        except OSError: continue
        out.append(p.stem)
    return sorted(out)


def failure_causes_line(root, now=None):
    """Failure-to-fix counts line from ops_state.json plus open queue files."""
    root, recs = pathlib.Path(root), {}
    data = json_load(root / "ops_state.json", {})
    recs = data.get("fixf", {}) if isinstance(data, dict) else {}
    if not isinstance(recs, dict): recs = {}
    open_c, fixed, recurred = set(), set(), set()
    for cause, rec in recs.items():
        state = rec.get("state", "open") if isinstance(rec, dict) else "open"
        (fixed if state == "fixed" else recurred if state == "recurred" else open_c).add(cause)
    rx = re.compile(r"^fixf-(.+?)-\d{8}(?:-(?:cont|retry\d*|r\d+|rq))*$")
    for d in ("queue", "taken", "queue-parked"):
        p = root / d
        if not p.is_dir(): continue
        for f in p.glob("fixf-*.md"):
            m = rx.match(f.stem)
            if not m: continue
            cause = m.group(1)
            if cause in fixed: fixed.discard(cause); open_c.add(cause)
            elif cause not in recs: open_c.add(cause)
    return f"failure causes: open fixf {len(open_c)} / fixed {len(fixed)} / recurred {len(recurred)}"


def _fmt_bytes(b):
    b = float(b or 0)
    for unit, scale in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if b >= scale: return f"{b / scale:.1f} {unit}"
    return f"{int(b)} B"


def _origin_label(repo, cache, git_text=None):
    repo = os.path.realpath(str(repo))
    if repo not in cache: cache[repo] = (git_text(repo, "remote", "get-url", "origin", timeout=10) if git_text else "") or repo
    return cache[repo]


def _repo_from_gitfile(path):
    g = path / ".git"
    try:
        if g.is_dir(): return str(path)
        if not g.is_file(): return None
        text = g.read_text(errors="replace")
    except OSError: return None
    m = re.search(r"^gitdir:\s*(.+?)\s*$", text, re.M)
    if not m: return None
    gd = m[1].strip()
    if not os.path.isabs(gd): gd = os.path.normpath(os.path.join(str(path), gd))
    gd, parts = os.path.normpath(gd), pathlib.Path(os.path.normpath(gd)).parts
    if "worktrees" in parts:
        i = len(parts) - 1 - parts[::-1].index("worktrees")
        return str(pathlib.Path(*parts[:i]))
    return str(pathlib.Path(*parts[:-1])) if parts and parts[-1] == ".git" else None


def _brief_cwd(root, name):
    for d in ["taken", "done", "queue", *[x.name for x in root.glob("queue-*") if x.is_dir()]]:
        for line in landing_state.brief_text(root, name, dirs=(d,)).splitlines()[:4]:
            if line.startswith("cwd:"): return line.split(":", 1)[1].strip()
    return ""


def work_disk_line(root, conf=None, top_origins=3, top_users=3, *, git_text=None):
    """One status line: work/ size vs cap and top disk-using worktrees by origin."""
    git_text = git_text or HOOKS.get("git_text")
    root, work, cap = pathlib.Path(root), pathlib.Path(root) / "work", float(settings.get("tidy.work_max_gb", conf if isinstance(conf, dict) else {}))
    head = f"work {_fmt_bytes(0)} (cap {cap:g} GB, hold at {cap * 1.2:g} GB): no worktrees"
    if not work.is_dir() or work.is_symlink(): return head
    try: paths = sorted((p for p in work.iterdir() if p.is_dir() and not p.is_symlink()), key=lambda p: p.name)
    except OSError: return head
    if not paths: return head
    sizes = {}
    try:
        r = subprocess.run(["du", "-sk", *[str(p) for p in paths]], capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\t", 1) if "\t" in line else line.split(None, 1)
                if len(parts) == 2 and parts[0].strip().isdigit(): sizes[os.path.realpath(parts[1].strip())] = int(parts[0]) * 1024
    except (OSError, subprocess.SubprocessError): pass
    for p in paths:
        rp = os.path.realpath(str(p))
        if rp in sizes: continue
        total = 0
        for dp, ds, fs in os.walk(p):
            for f in fs:
                try: total += os.lstat(os.path.join(dp, f)).st_size
                except OSError: pass
        sizes[rp] = total
    cache, by = {}, {}
    for p in paths:
        size, repo, cwd = sizes.get(os.path.realpath(str(p)), 0), _repo_from_gitfile(p), ""
        if not repo:
            cwd = _brief_cwd(root, p.name)
            if cwd:
                repo = _repo_from_gitfile(pathlib.Path(cwd))
                if not repo and git_text:
                    if out := git_text(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", timeout=10):
                        c = os.path.realpath(out)
                        repo = os.path.dirname(c) if os.path.basename(c) == ".git" else c
        origin = _origin_label(repo, cache, git_text) if repo else (p.name.split("-", 1)[0] if "-" in p.name else p.name)
        rec = by.setdefault(origin, {"bytes": 0, "users": []})
        rec["bytes"] += size; rec["users"].append((size, f"work/{p.name}"))
    total = sum(v["bytes"] for v in by.values())
    head = f"work {_fmt_bytes(total)} (cap {cap:g} GB, hold at {cap * 1.2:g} GB)" + (", over cap" if total > cap * 1024 ** 3 else "")
    parts = []
    for origin, rec in sorted(by.items(), key=lambda kv: (-kv[1]["bytes"], kv[0]))[:max(1, top_origins)]:
        users = ", ".join(f"{n} {_fmt_bytes(sz)}" for sz, n in sorted(rec["users"], key=lambda x: (-x[0], x[1]))[:max(1, top_users)])
        parts.append(f"{origin} {_fmt_bytes(rec['bytes'])}: {users}")
    return head + ": top by origin: " + " | ".join(parts)


def save_work_disk(root, conf=None):
    """The tidy step measures work/ (a `du` of a million files) and leaves the line here; `swarm status` only reads it."""
    (pathlib.Path(root) / "work_disk.txt").write_text(f"{work_disk_line(root, conf)} (measured {time.strftime('%d %b %H:%MZ', time.gmtime())})\n")


def saved_work_disk(root):
    try: line = (pathlib.Path(root) / "work_disk.txt").read_text(errors="replace").strip()
    except OSError: line = "work: not measured yet (the next tidy step does)"
    hold = disk_hold(root, _config._parsed(_config.active_path()).get("tidy"))
    return f"{line}\nheld: {hold}; no job starts" if hold else line


def disk_hold(root, tidy=None):
    """Why the disk holds new jobs, else ''. Both limits must be passed: a small share of a big disk is still plenty of room."""
    tidy, work = tidy or {}, pathlib.Path(root) / "work"
    try: u = shutil.disk_usage(str(work if work.exists() else root))
    except OSError: return ""
    pct, gb = 100.0 * u.free / u.total if u.total else 100.0, u.free / 1024 ** 3
    low, low_gb = float(tidy.get("min_free_pct", 15)), float(tidy.get("min_free_gb", 20))
    return f"disk has {gb:.0f} GB free ({pct:.0f}%), under tidy.min_free_pct {low:g}% and tidy.min_free_gb {low_gb:g}" if pct < low and gb < low_gb else ""


def news_display(root=".", n=10):
    """The newest n SWARM_NEWS.md entries (3 non-comment lines each), newest first."""
    try: text = (pathlib.Path(root) / "SWARM_NEWS.md").read_text(encoding="utf-8", errors="replace")
    except OSError: return ""
    lines = [s.rstrip() for s in text.splitlines() if s.strip() and not s.startswith("#")]
    return "\n\n".join("\n".join(lines[i:i + 3]) for i in range(0, min(len(lines), 3 * n), 3))


REJECT_REASONS = ("wrong", "incomplete", "tests-fail", "off-brief", "bloat", "bad-brief")
WHY_RE = re.compile(r"\b(?:(dup-of):([\w.-]+)|(landed):([0-9a-fA-F]{7,64})(?:@[\w.-]+)?|(superseded-by):([\w./-]+(?:@[0-9a-fA-F]{7,64})?)|(carried-by):([\w./-]+(?:@[0-9a-fA-F]{7,64})?)|(operator)\b(?:[ \t]*:[ \t]*(.*))?|(void)\b[ \t]*:?[ \t]*(.*)|(rejected):(.+))")


def _git(repo, *args, timeout=15):
    """Keep stdout even on failure and use status 1 when git cannot run."""
    try:
        r = _config.git_process(repo, *args, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired): return 1, ""


def default_branch(repo):
    from .config import default_branch as resolve  # proof imports history
    return resolve(repo)


def _default_refs(main):
    return (main,) if main.startswith("origin/") else (main, f"origin/{main}")


def parse_why(text):
    if not (m := WHY_RE.search(text or "")): return "", ""
    if m.group(1): return "dup-of", m.group(2)
    if m.group(3): return "landed", m.group(4).lower()
    if m.group(5): return "superseded-by", m.group(6)
    if m.group(7): return "carried-by", m.group(8)
    if m.group(11): return "void", (m.group(12) or "").strip()
    if m.group(13): return "rejected", (m.group(14) or "").strip()
    return "operator", (m.group(10) or "").strip()


def repo_of(cwd):
    rc, out = _git(cwd, "rev-parse", "--show-toplevel")
    return os.path.realpath(out) if rc == 0 and out else ""


def _on_default(repo, full):
    main = default_branch(repo)
    for ref in _default_refs(main):
        if _git(repo, "rev-parse", "--verify", "-q", ref + "^{commit}")[0] == 0 and _git(repo, "merge-base", "--is-ancestor", full, ref)[0] == 0:
            return True
    return False


def verify_landed_sha(cwd, sha, repos=(), equivalent=None):
    """(full sha, repo label) when sha is on a default branch, or equivalent(repo, sha) says its work is."""
    for repo in dict.fromkeys([repo_of(cwd), *(os.path.realpath(r) for r in repos if os.path.isdir(r))]):
        if not repo: continue
        rc, full = _git(repo, "rev-parse", "--verify", "-q", str(sha) + "^{commit}")
        if rc == 0 and full and (_on_default(repo, full) or (equivalent and equivalent(repo, full))):
            return full, "" if repo == repo_of(cwd) else os.path.basename(repo)
    return "", ""


def _ignorable(path):
    return bool(re.search(r"(^|/)out/[^/]*\.log$|(^|/)(RV\d?[-_][^/]*|REVIEW(?:[-_][^/]*)?|REPORT[^/]*|AUDIT-[^/]*)\.md$|^reports/[^/]*\.md$", path, re.I))


def lacks(cwd, sha, branch):
    ref = branch if re.fullmatch(r"[0-9a-f]{7,40}", branch or "") else "refs/heads/" + (branch or "")
    if not branch or _git(cwd, "rev-parse", "--verify", "-q", ref + "^{commit}")[0]: return False
    if _git(cwd, "merge-base", "--is-ancestor", ref, sha)[0] == 0: return False
    rc, out = _git(cwd, "cherry", sha, ref)
    if rc == 0 and not any(l.startswith("+") for l in out.splitlines()): return False
    base = _git(cwd, "merge-base", sha, ref)[1]
    if not base: return True
    touched = [f for f in _git(cwd, "diff", "--name-only", base, ref)[1].splitlines() if f]
    if not touched: return False
    return not all(_ignorable(f) for f in _git(cwd, "diff", "--name-only", sha, ref, "--", *touched)[1].splitlines() if f)


def validate_why(text, cwd="", own=(), repos=(), equivalent=None):
    kind, target = parse_why(text)
    if not kind:
        return False, "--why must carry dup-of:<id>, landed:<sha>, superseded-by:<id>, carried-by:<id>, operator: <reason>, void: <reason> or rejected:<reason>", "", ""
    if kind == "operator" and not target:
        return False, "operator needs a reason: --why 'operator: <what was said>'", kind, target
    if kind == "void" and not target:
        return False, "void needs a reason: --why 'void: <why this brief is void>'", kind, target
    if kind == "rejected" and not target.strip(): return False, "rejected needs a reason: --why 'rejected: <why this work was rejected>'", kind, target
    if kind == "landed":
        full, where = verify_landed_sha(cwd or ".", target, repos, equivalent)
        if not full:
            return False, f"landed:{target} is not a commit on the default branch or its origin counterpart in this or any configured repo (no fetch)", kind, target
        check = next((r for r in repos if os.path.basename(r) == where), cwd or ".") if where else (cwd or ".")
        if missing := [b for b in own if lacks(check, full, b)]:
            return False, f"landed:{target} does not hold the work on {', '.join(missing)} (checked commits, cherry-pick and touched files in {where or 'this repo'})", kind, target
        target = f"{full}@{where}" if where else full
    return True, "", kind, target


def ahead_counts(cwd, branches):
    repo = repo_of(cwd)
    if not repo or not (main := default_branch(repo)): return {}
    out = {}
    for br in branches or []:
        if not br or _git(repo, "rev-parse", "--verify", "-q", "refs/heads/" + br + "^{commit}")[0]: continue
        for base in _default_refs(main):
            rc, cnt = _git(repo, "rev-list", "--count", f"{base}..{br}")
            if rc == 0:
                try: n = int(cnt or "0")
                except ValueError: n = 0
                if n: out[br] = n
                break
    return out


def ahead_note(counts):
    return "; unmerged branch commits retained: " + ", ".join(f"{b} {n} ahead" for b, n in sorted(counts.items())) if counts else ""


def successor_id(text):
    kind, target = parse_why(text)
    return target if kind in ("dup-of", "superseded-by", "carried-by") else ""


def rejected_branches(root):
    try: lines = (pathlib.Path(root) / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError: return {}
    return {c[0].strip(): c[1] for c in (l.split("\t") for l in lines) if len(c) > 1 and parse_why(c[1])[0] == "rejected"}


def dropped_branches(root):
    """Branch names with a deliberate row in dropped.tsv (first column); the '-' placeholder is ignored."""
    try: lines = (pathlib.Path(root) / "dropped.tsv").read_text(errors="replace").splitlines()
    except OSError: return set()
    out = set()
    for line in lines:
        cells = line.split("\t")
        if cells and cells[0].strip() and cells[0].strip() != "-": out.add(cells[0].strip())
    return out


def append_dropped(root, branches, why, successor=None):
    root, branches = pathlib.Path(root), [str(b) for b in branches if b] or ["-"]
    succ = successor_id(why) if successor is None else str(successor or "")
    clean = lambda x: re.sub(r"\s+", " ", str(x)).strip()
    lines = "".join("\t".join((clean(br), clean(why), clean(succ))) + "\n" for br in branches)
    parent = os.path.dirname(os.path.abspath(root / "dropped.tsv"))
    if parent: os.makedirs(parent, exist_ok=True)
    with open(root / "dropped.tsv", "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try: f.write(lines); f.flush()
        finally: fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _review_brief_sha(root, stem):
    """The commit one review brief names, following a continuation or retry to the brief it continues."""
    while stem:
        for d in ("done", "queue-merged", "taken", "queue"):
            try: text = (pathlib.Path(root) / d / f"{stem}.md").read_text(errors="replace")
            except OSError: continue
            if sha := _brief.review_sha(text): return sha
        up = re.sub(r"-(cont|retry|nodiff)$", "", stem)
        stem = "" if up == stem else up
    return ""


def review_verdict_shas(path, tid, prefix="") -> tuple[bool, list[str]]:
    """(a reviewed row exists, shas named in its detail or brief) for rv/rv2 reviews of one logical target."""
    found = []
    for r in rows(path):
        if r.status != "reviewed" or (prefix and not r.job_id.startswith(prefix + "-")) or not (m := re.match(r"rv\d*-(.+)$", r.job_id or "")): continue
        if CHAIN_RE.sub("", m[1].removesuffix("-nodiff")) == tid: found.append(r)
    root = pathlib.Path(path).parent
    shas = [x for r in found for x in re.findall(r"\b[0-9a-f]{7,40}\b", r.detail or "")]
    shas += [s for r in found if (s := _review_brief_sha(root, r.job_id))]
    return bool(found), list(dict.fromkeys(shas))


CHAIN_RE = re.compile(r"(-cont|-retry|-rq\d*)+$")
_NOTE_STATUSES = {"task row skipped", "requeue skipped", "take failed", "output taken from"}
def _is_note(r): return r.lane == "-" and r.status in _NOTE_STATUSES


def latest_rows_all(root, tail=6000):
    """{job id: last status row}; tail=0 searches the whole ledger; a lane-less note loses to a real row."""
    found = rows(status_file(root)); found = found[-tail:] if tail else found
    notes = {r.job_id: r.cells for r in found if _is_note(r) and r.job_id != "-"}
    return {**notes, **{r.job_id: r.cells for r in found if not _is_note(r) and r.job_id != "-"}}


def final_row(root, tid):
    """The last status row of the job's -cont/-retry/-rq chain; a lane-less note loses to a real row."""
    base = CHAIN_RE.sub("", tid); rws = [r for r in rows(status_file(root))[-6000:] if r.job_id != "-" and CHAIN_RE.sub("", r.job_id) == base]
    real = [r for r in rws if not _is_note(r)]; return (real or rws)[-1].raw.split("\t") if rws else None


def brief_line(root, conf, ids=None):
    """Queued/ready/stalled counts, or one `ID state` line per requested ID (queued when only in the queue, unknown flagged)."""
    root = pathlib.Path(root)
    if ids:
        last = {r.job_id: r.status for r in rows(status_file(root)) if r.job_id != "-"}
        queued = {p.stem for p in (root / "queue").glob("*.md")}
        return "\n".join(f"{tid} {last.get(tid) or ('queued' if tid in queued else 'unknown')}" for tid in ids)
    snap = snapshot(root, conf)
    return f"queued {snap['queue']['total']} ready {snap['ready_count']} stalled {len(snap['stalled'])}"


def history_lines(root, pattern, limit=10, full=False):
    """Last `limit` STATUS.tsv events whose job id matches the regex, chronological; full keeps the raw rows."""
    rx = re.compile(pattern)
    found = [r for r in rows(status_file(root)) if r.job_id != "-" and rx.search(r.job_id)]
    n = max(0, int(limit))
    return [r.raw if full else f"{r.ts}\t{r.job_id}\t{r.status}" for r in (found[-n:] if n else [])]


def status_extra(root, conf, a):
    """Output for `swarm status --history` / `--brief`, or None when neither flag is set; ValueError on a bad regex."""
    if (pattern := getattr(a, "history", None)) is not None:
        try: return "\n".join(history_lines(root, pattern, getattr(a, "limit", 10), getattr(a, "all", False)))
        except re.error as e: raise ValueError(f"bad history regex {pattern!r}: {e}") from e
    if getattr(a, "brief", False):
        return brief_line(root, conf, getattr(a, "ids", None))
    return None


def briefs_line(root, days=7):
    """One status line: bounced/auto-fixed/split briefs over the last days."""
    root, cutoff, c = pathlib.Path(root), time.time() - days * 86400, collections.Counter()
    try:
        for l in (root / "BRIEFS.tsv").read_text(errors="replace").splitlines():
            f = l.split("\t")
            if len(f) > 2 and (ep := ts_epoch(f[0])) and ep >= cutoff: c[f[1]] += 1
    except OSError: pass
    c["split"] += sum(1 for r in rows(status_file(root)) if r.status == "split" and (ep := ts_epoch(r.ts)) and ep >= cutoff)
    d = root / "queue-rejected"
    for p in (d.glob("*.md") if d.is_dir() else ()):
        try:
            if p.stat().st_mtime >= cutoff: c["bounced"] += 1
        except OSError: pass
    return f"briefs {days}d: bounced {c['bounced']}, duplicate {c['duplicate']}, auto-fixed {c['auto-fixed']}, split {c['split']}"


def ages(rows, now):
    """Minutes before now for each STATUS row: dated rows are exact, undated rows walk the gaps back from the newest dated anchor."""
    eps, mins = [], []
    for r in rows:
        ep, md, _ = row_stamp(r); eps.append(ep); mins.append(md if ep is None else int(ep % 86400 // 60))
    nowep = now.replace(tzinfo=now.tzinfo or dt.timezone.utc).timestamp(); nowmd = int(nowep % 86400 // 60)
    out, age, prevmd = [0.0] * len(mins), None, None
    for i in range(len(mins) - 1, -1, -1):
        ep, md = eps[i], mins[i]
        if ep is not None: age = (nowep - ep) / 60.0
        elif md is not None: age = (nowmd - md) % 1440 if age is None else age + ((prevmd - md) % 1440 if prevmd is not None else 0)
        out[i] = age if age is not None else 0.0
        prevmd = md if md is not None else prevmd
    return out
