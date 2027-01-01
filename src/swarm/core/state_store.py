"""Single-source WAL SQLite event store and projections for swarm state (PR1, additive).

The event log (`job_events`) is the total order; `job_state`, `landing_state` and
`drops` are projections updated in the same short write transaction as their event.
Dropped-branch and STATUS writes go through `append_dropped` and `append_status`:
the store records the event first, then the old file is still appended for readers.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
from urllib.parse import quote

from . import status_line as _status
from .landing.state import json_read, ready_path, successor_id, train_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  job_id TEXT,
  lane TEXT,
  kind TEXT,
  payload TEXT,
  idempotency_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS job_events_job_seq ON job_events(job_id, seq);
CREATE INDEX IF NOT EXISTS job_events_kind_ts ON job_events(kind, ts);
CREATE TABLE IF NOT EXISTS job_state (
  job_id TEXT PRIMARY KEY,
  lane TEXT,
  status TEXT,
  step TEXT,
  updated_at TEXT,
  seq INTEGER
);
CREATE INDEX IF NOT EXISTS job_state_status ON job_state(status);
CREATE INDEX IF NOT EXISTS job_state_lane ON job_state(lane);
CREATE TABLE IF NOT EXISTS landing_state (
  repo TEXT,
  branch TEXT,
  state TEXT,
  sha TEXT,
  updated_at TEXT,
  seq INTEGER,
  PRIMARY KEY(repo, branch)
);
CREATE TABLE IF NOT EXISTS drops (
  branch TEXT PRIMARY KEY,
  why TEXT,
  successor TEXT,
  ts TEXT
);
"""

TERMINAL_JOB_STATES = frozenset({
    "ok", "done", "fail", "failed", "dropped", "cancelled", "canceled", "closed", "error",
    "stuck", "requeued", "noop", "no_work", "reviewed", "archived", "groomed",
})
TERMINAL_STATUS_PREFIXES = ("fail", "drop", "cancel", "error")
_LANE_RE = re.compile(r"^lane[ \t]*:[ \t]*(\S+)", re.I)


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ensure_schema(con: sqlite3.Connection) -> None:
    """Create the event log and projection tables if they are absent."""
    con.executescript(SCHEMA)


def open_store(path, readonly: bool = False) -> sqlite3.Connection:
    """Open the store in WAL mode (writable) or read-only URI mode.

    A writable open creates the schema and sets busy_timeout=30000 and
    synchronous=FULL. A read-only open enforces `query_only=ON` so writes fail.
    """
    p = pathlib.Path(path)
    if readonly:
        uri = f"file:{quote(str(p))}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=30.0)
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA query_only=ON")
        return con
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=30.0, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA synchronous=FULL")
    ensure_schema(con)
    return con


def store_path(root) -> pathlib.Path:
    """Path of the state store database under a state root."""
    return pathlib.Path(root) / "state.sqlite"


def _drop_rows(root):
    """Non-blank, non-comment dropped.tsv rows as (branch, why, successor)."""
    try:
        lines = (pathlib.Path(root) / "dropped.tsv").read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    out = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cells = (line.split("\t") + ["", "", ""])[:3]
        out.append(tuple(c.strip() for c in cells))
    return out


def _drop_key(index: int, branch: str, why: str, successor: str) -> str:
    digest = hashlib.sha1(f"{why}\0{successor}".encode("utf-8", "replace")).hexdigest()[:20]
    return f"drop:{index}:{branch}:{digest}"


def migrate_dropped(con: sqlite3.Connection, root) -> int:
    """Idempotently import existing dropped.tsv rows into the drops projection."""
    rows = _drop_rows(root)
    existing = {r[0] for r in con.execute(
        "SELECT idempotency_key FROM job_events WHERE idempotency_key IS NOT NULL")}
    inserted = 0
    for i, (branch, why, successor) in enumerate(rows):
        if not branch or branch == "-":
            continue
        key = _drop_key(i, branch, why, successor)
        if key in existing:
            continue
        payload = {"legacy": "drop", "branch": branch, "why": why, "successor": successor}
        _, new = _emit(con, "-", "baseline.drop", payload=payload, idempotency_key=key)
        inserted += int(new)
        existing.add(key)
    return inserted


def _status_key(index: int, raw: str) -> str:
    digest = hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]
    return f"status:{index}:{digest}"


def _status_lines(root):
    """Parseable status ledger rows as (line_index, Row, raw)."""
    try:
        lines = (_status.status_file(root)).read_text(
            encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    out = []
    for i, raw in enumerate(lines):
        row = _status.parse_line(raw)
        if row is not None:
            out.append((i, row, raw))
    return out


def migrate_status(con: sqlite3.Connection, root) -> int:
    """Idempotently import existing status ledger rows into the job_events/job_state projection."""
    inserted = 0
    for i, row, raw in _status_lines(root):
        payload = {"legacy": "status", "ts": row.ts, "status": row.status,
                   "detail": row.detail, "raw": raw}
        _, new = _emit(con, row.job_id, "baseline.status", lane=row.lane or "",
                       payload=payload, idempotency_key=_status_key(i, raw))
        inserted += int(new)
    return inserted


_STATUS_COUNTS = {}   # ledger path -> (ino, size, line count, ends with newline, tail): appends count only the new bytes
_STATUS_TAIL = 64


def _status_line_count(path):
    """Line count of the status ledger, extended from the appended bytes instead of re-reading the whole file per append."""
    try: st = os.stat(path)
    except OSError: _STATUS_COUNTS.pop(str(path), None); return 0
    key = str(path); ent = _STATUS_COUNTS.get(key)
    with open(path, "rb") as fh:
        if ent and ent[0] == st.st_ino and st.st_size >= ent[1]:
            ino, size0, count0, ends0, tail0 = ent
            if not tail0:
                if st.st_size == size0: return count0
            else:
                fh.seek(size0 - len(tail0)); probe = fh.read(len(tail0))
                if probe == tail0:
                    if st.st_size == size0: return count0
                    fh.seek(size0); data = fh.read()
                    added = data.count(b"\n")
                    count = count0 + added - (0 if ends0 or not added else 1)
                    tail = (tail0 + data)[-_STATUS_TAIL:]
                    _STATUS_COUNTS[key] = (ino, size0 + len(data), count, data.endswith(b"\n") if data else ends0, tail)
                    return count
        fh.seek(0)
        count, tail = 0, b""
        while chunk := fh.read(1 << 20):
            count += chunk.count(b"\n"); tail = (tail + chunk)[-_STATUS_TAIL:]
        ends = tail.endswith(b"\n")
        if st.st_size and not ends: count += 1
        if len(_STATUS_COUNTS) >= 64: _STATUS_COUNTS.pop(next(iter(_STATUS_COUNTS)))
        _STATUS_COUNTS[key] = (st.st_ino, st.st_size, count, ends, tail)
        return count

def append_status(root, line: str) -> str:
    """Record one STATUS line in the store, then append the same line to status ledger."""
    root = pathlib.Path(root)
    path = _status.status_file(root)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    row = _status.parse_line(line)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            index = _status_line_count(path)
            con = _thread_store(root)
            if not con.execute(
                    "SELECT 1 FROM job_events WHERE kind IN ('status','baseline.status') LIMIT 1"
            ).fetchone():
                migrate_status(con, root)
            if row is not None:
                payload = {"ts": row.ts, "lane": row.lane, "status": row.status,
                           "detail": row.detail, "raw": line}
                emit_event(con, row.job_id, "status", lane=row.lane or "",
                           payload=payload, idempotency_key=_status_key(index, line))
            f.write(line + "\n")
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return line


def _ready_key(index: int, raw: str) -> str:
    digest = hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:20]
    return f"ready:{index}:{digest}"


def _ready_rows_from_text(text):
    """Non-blank, non-comment landing-board rows as (line_index, raw, cells)."""
    out = []
    for i, raw in enumerate(text.splitlines()):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        out.append((i, raw, raw.split("\t")))
    return out


def _emit_ready(con: sqlite3.Connection, root, text: str) -> int:
    inserted = 0
    for i, raw, cells in _ready_rows_from_text(text):
        if len(cells) < 2 or not cells[0].strip() or not cells[1].strip():
            continue
        repo, branch = cells[0].strip(), cells[1].strip()
        state = cells[5].strip() if len(cells) > 5 else ""
        payload = {
            "legacy": "ready", "repo": repo, "branch": branch, "state": state,
            "ahead": cells[2].strip() if len(cells) > 2 else "",
            "rv": cells[3].strip() if len(cells) > 3 else "",
            "rv2": cells[4].strip() if len(cells) > 4 else "",
            "warning": cells[6].strip() if len(cells) > 6 else "",
            "raw": raw,
        }
        _, new = _emit(con, "-", "landing.ready", payload=payload,
                       idempotency_key=_ready_key(i, raw))
        inserted += int(new)
    return inserted


def migrate_ready(con: sqlite3.Connection, root) -> int:
    """Idempotently import existing landing-board rows into the landing_state projection."""
    try:
        text = pathlib.Path(ready_path(root)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return _emit_ready(con, root, text)


def record_ready(root, text: str) -> int:
    """Record the landing-board rows in the store before the table is replaced for readers."""
    con = _thread_store(root)
    return _emit_ready(con, root, text)


def _emit_train(con: sqlite3.Connection, data) -> int:
    branches = data.get("branches") if isinstance(data, dict) else None
    if not isinstance(branches, dict):
        return 0
    inserted = 0
    for branch, row in branches.items():
        if not isinstance(row, dict):
            continue
        payload = {
            "legacy": "train", "repo": str(row.get("repo", "")),
            "branch": str(branch), "state": str(row.get("state", "")),
            "sha": str(row.get("sha", "")), "row": row,
        }
        digest = hashlib.sha1(json.dumps([branch, row], sort_keys=True, default=str)
                              .encode("utf-8", "replace")).hexdigest()[:20]
        _, new = _emit(con, "-", "landing.train", payload=payload,
                       idempotency_key=f"train:{digest}")
        inserted += int(new)
    return inserted


def migrate_train(con: sqlite3.Connection, root) -> int:
    """Idempotently import merge-train branch rows into the landing_state projection."""
    return _emit_train(con, json_read(train_path(root), {}))


def record_train(root, data) -> int:
    """Record merge-train branch rows in the store alongside the merge-train file mirror."""
    return _emit_train(_thread_store(root), data)


def open_root(root, readonly: bool = False) -> sqlite3.Connection:
    """Open the store under `root`; a writable open migrates existing dropped.tsv, status ledger, landing-board and train rows first."""
    con = open_store(store_path(root), readonly=readonly)
    if not readonly:
        try:
            migrate_dropped(con, root)
            migrate_status(con, root)
            migrate_ready(con, root)
            migrate_train(con, root)
        except Exception:
            con.close()
            raise
    return con


_THREAD = threading.local()


def _thread_store(root) -> sqlite3.Connection:
    """One writable connection per thread and store file: appends pay one commit, not an open and a checkpoint."""
    conns = _THREAD.__dict__.setdefault("conns", {})
    path = str(store_path(root))
    if path not in conns:
        conns[path] = open_store(path)
    return conns[path]


def append_dropped(root, branches, why, successor=None):
    """Record dropped branches in the store, then append the same rows to dropped.tsv."""
    root, branches = pathlib.Path(root), [str(b) for b in branches if b] or ["-"]
    succ = successor_id(why) if successor is None else str(successor or "")
    clean = lambda x: re.sub(r"\s+", " ", str(x)).strip()
    rows = [(clean(br), clean(why), clean(succ)) for br in branches]
    lines = "".join("\t".join(row) + "\n" for row in rows)
    parent = os.path.dirname(os.path.abspath(root / "dropped.tsv"))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(root / "dropped.tsv", "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            start = len(_drop_rows(root))
            con = _thread_store(root)
            migrate_dropped(con, root)
            for j, (branch, clean_why, clean_succ) in enumerate(rows):
                payload = {"branch": branch, "why": clean_why, "successor": clean_succ}
                emit_event(con, "-", "drop", payload=payload,
                           idempotency_key=_drop_key(start + j, branch, clean_why, clean_succ))
            f.write(lines)
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _json_payload(payload) -> str:
    if payload is None:
        return "{}"
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _decode_payload(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _project(con: sqlite3.Connection, seq: int, ts: str, job_id: str, lane: str,
             kind: str, payload: dict) -> None:
    k = (kind or "").lower()
    p = payload if isinstance(payload, dict) else {}
    if k == "drop" or k.endswith(".drop") or k.endswith("_drop"):
        branch = str(p.get("branch") or (job_id if job_id and job_id != "-" else "") or "")
        if branch:
            con.execute(
                "INSERT INTO drops(branch, why, successor, ts) VALUES(?,?,?,?) "
                "ON CONFLICT(branch) DO UPDATE SET why=excluded.why, "
                "successor=excluded.successor, ts=excluded.ts",
                (branch, str(p.get("why", p.get("reason", ""))),
                 str(p.get("successor", "")), ts),
            )
        return
    if k == "landing" or k.startswith("landing.") or k.endswith(".landing"):
        branch = str(p.get("branch") or (job_id if job_id and job_id != "-" else "") or "")
        if branch:
            repo = str(p.get("repo", ""))
            state = str(p.get("state", p.get("status", kind)))
            sha = str(p.get("sha", ""))
            con.execute(
                "INSERT INTO landing_state(repo, branch, state, sha, updated_at, seq) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(repo, branch) DO UPDATE SET "
                "state=excluded.state, sha=excluded.sha, "
                "updated_at=excluded.updated_at, seq=excluded.seq",
                (repo, branch, state, sha, ts, seq),
            )
        return
    if job_id and job_id != "-":
        status = str(p.get("status", kind))
        step = str(p.get("step", kind))
        con.execute(
            "INSERT INTO job_state(job_id, lane, status, step, updated_at, seq) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET "
            "lane=excluded.lane, status=excluded.status, step=excluded.step, "
            "updated_at=excluded.updated_at, seq=excluded.seq",
            (job_id, lane or str(p.get("lane", "")), status, step, ts, seq),
        )


def _emit(con: sqlite3.Connection, job_id: str, kind: str, *, lane: str = "",
          payload=None, idempotency_key=None, ts: str | None = None):
    raw = _json_payload(payload)
    decoded = _decode_payload(raw)
    stamp = ts or _utc_now()
    if con.in_transaction:
        con.execute("SAVEPOINT state_store_emit")
        nested = True
    else:
        con.execute("BEGIN IMMEDIATE")
        nested = False
    try:
        if idempotency_key is not None:
            row = con.execute(
                "SELECT seq FROM job_events WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                if nested:
                    con.execute("RELEASE SAVEPOINT state_store_emit")
                else:
                    con.execute("COMMIT")
                return int(row[0]), False
        cur = con.execute(
            "INSERT INTO job_events(ts, job_id, lane, kind, payload, idempotency_key) "
            "VALUES(?,?,?,?,?,?)",
            (stamp, job_id, lane, kind, raw, idempotency_key),
        )
        seq = int(cur.lastrowid)
        _project(con, seq, stamp, job_id, lane, kind, decoded)
        if nested:
            con.execute("RELEASE SAVEPOINT state_store_emit")
        else:
            con.execute("COMMIT")
        return seq, True
    except Exception:
        if nested:
            con.execute("ROLLBACK TO SAVEPOINT state_store_emit")
            con.execute("RELEASE SAVEPOINT state_store_emit")
        else:
            con.execute("ROLLBACK")
        raise


def emit_event(con: sqlite3.Connection, job_id: str, kind: str, *, lane: str = "",
               payload=None, idempotency_key=None) -> int:
    """Append one event and update its projection atomically; returns its seq.

    With `idempotency_key`, a repeat returns the original seq and changes nothing.
    """
    seq, _ = _emit(con, job_id, kind, lane=lane, payload=payload,
                   idempotency_key=idempotency_key)
    return seq


def query_events(con: sqlite3.Connection, since_seq: int = 0, limit: int = 500) -> list[dict]:
    """Events with seq > since_seq in order, with payload decoded from JSON."""
    rows = con.execute(
        "SELECT seq, ts, job_id, lane, kind, payload, idempotency_key "
        "FROM job_events WHERE seq>? ORDER BY seq LIMIT ?",
        (int(since_seq), int(limit)),
    ).fetchall()
    return [
        {
            "seq": r[0], "ts": r[1], "job_id": r[2], "lane": r[3],
            "kind": r[4], "payload": _decode_payload(r[5]), "idempotency_key": r[6],
        }
        for r in rows
    ]


def _terminal_status(status) -> bool:
    s = str(status or "").strip().lower()
    return s in TERMINAL_JOB_STATES or s.startswith(TERMINAL_STATUS_PREFIXES)


def _rows(con, sql):
    return [dict(zip([c[0] for c in cur.description], row)) for cur in [con.execute(sql)] for row in cur.fetchall()]


def snapshot(con: sqlite3.Connection) -> dict:
    """Cheap state counts, max seq, active jobs and landing summary for UI polling."""
    max_seq = con.execute("SELECT coalesce(max(seq),0) FROM job_events").fetchone()[0]
    counts = {
        "events": con.execute("SELECT count(*) FROM job_events").fetchone()[0],
        "jobs": con.execute("SELECT count(*) FROM job_state").fetchone()[0],
        "landing": con.execute("SELECT count(*) FROM landing_state").fetchone()[0],
        "drops": con.execute("SELECT count(*) FROM drops").fetchone()[0],
    }
    jobs = con.execute(
        "SELECT job_id, lane, status, step, updated_at, seq FROM job_state ORDER BY seq DESC"
    ).fetchall()
    active = [
        {"job_id": r[0], "lane": r[1], "status": r[2], "step": r[3],
         "updated_at": r[4], "seq": r[5]}
        for r in jobs if not _terminal_status(r[2])
    ]
    landing = _rows(
        con,
        "SELECT repo, branch, state, sha, updated_at, seq FROM landing_state "
        "ORDER BY repo, branch",
    )
    landing_counts: dict[str, int] = {}
    for row in landing:
        key = str(row.get("state") or "")
        landing_counts[key] = landing_counts.get(key, 0) + 1
    return {
        "max_seq": int(max_seq or 0),
        "counts": counts,
        "active_jobs": active,
        "landing": landing,
        "landing_counts": landing_counts,
    }


def _brief_lane(path: pathlib.Path) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(8):
                line = fh.readline()
                if not line:
                    break
                m = _LANE_RE.match(line.strip())
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ""


def _latest_status(path):
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        row = _status.parse_line(line)
        if row is not None:
            out[row.job_id] = row
    return out


def import_baseline(con: sqlite3.Connection, root) -> dict:
    """Idempotently import current job, drop and brief-location state from `root`.

    History rows are read through `swarm.core.history`; brief files are scanned
    from the queue, taken and done folders. Returns counts of newly inserted events.
    """
    root = pathlib.Path(root)
    inserted = {"status": 0, "drops": 0, "briefs": 0}
    seen_jobs: dict[str, dict] = {}

    latest = {}
    for i, row, raw in _status_lines(root):
        if row.job_id and row.job_id != "-":
            latest[row.job_id] = (i, row, raw)
    for job_id in sorted(latest):
        i, row, raw = latest[job_id]
        payload = {
            "legacy": "status", "ts": row.ts, "status": row.status,
            "detail": row.detail, "raw": raw,
        }
        _, new = _emit(con, job_id, "baseline.status",
                       lane=row.lane or "", payload=payload,
                       idempotency_key=_status_key(i, raw))
        inserted["status"] += int(new)
        seen_jobs[job_id] = {"lane": row.lane or "", "status": row.status}

    inserted["drops"] += migrate_dropped(con, root)

    for place in ("queue", "taken", "done"):
        folder = root / place
        try:
            paths = sorted(folder.glob("*.md"))
        except OSError:
            paths = []
        for path in paths:
            job_id = path.stem
            if not job_id or job_id in seen_jobs:
                continue
            key = f"baseline:brief:{place}:{job_id}"
            _, new = _emit(
                con, job_id, f"baseline.{place}",
                lane=_brief_lane(path),
                payload={"legacy": "brief", "place": place, "status": place,
                         "step": "baseline", "path": str(path.name)},
                idempotency_key=key,
            )
            inserted["briefs"] += int(new)
    return inserted
