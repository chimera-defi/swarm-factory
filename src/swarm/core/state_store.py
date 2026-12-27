"""Single-source WAL SQLite event store and projections for swarm state (PR1, additive).

The event log (`job_events`) is the total order; `job_state`, `landing_state` and
`drops` are projections updated in the same short write transaction as their event.
This module is standalone: no existing caller imports it yet.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import sqlite3
import time
from urllib.parse import quote

from . import history as _history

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


def import_baseline(con: sqlite3.Connection, root) -> dict:
    """Idempotently import current job, drop and brief-location state from `root`.

    History rows are read through `swarm.core.history`; brief files are scanned
    from the queue, taken and done folders. Returns counts of newly inserted events.
    """
    root = pathlib.Path(root)
    inserted = {"status": 0, "drops": 0, "briefs": 0}
    seen_jobs: dict[str, dict] = {}

    status_path = _history.status_file(root)
    latest = _history.latest_by_id(status_path)
    for job_id in sorted(latest):
        row = latest[job_id]
        if not job_id or job_id == "-":
            continue
        payload = {
            "legacy": "status", "ts": row.ts, "status": row.status,
            "detail": row.detail, "raw": row.raw,
        }
        key = "baseline:status:" + hashlib.sha1(
            f"{job_id}\0{row.raw}".encode("utf-8", "replace")
        ).hexdigest()[:20]
        _, new = _emit(con, job_id, "baseline.status",
                       lane=row.lane or "", payload=payload, idempotency_key=key)
        inserted["status"] += int(new)
        seen_jobs[job_id] = {"lane": row.lane or "", "status": row.status}

    dropped_path = root / "dropped.tsv"
    drops: dict[str, dict] = {}
    try:
        lines = dropped_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cells = (line.split("\t") + ["", "", ""])[:3]
        branch, why, successor = (c.strip() for c in cells)
        if branch and branch != "-":
            drops[branch] = {"why": why, "successor": successor}
    for branch in sorted(drops):
        rec = drops[branch]
        payload = {"legacy": "drop", "branch": branch, "why": rec["why"],
                   "successor": rec["successor"]}
        drop_key = "baseline:drop:" + branch + ":" + hashlib.sha1(
            f"{rec['why']}\0{rec['successor']}".encode("utf-8", "replace")
        ).hexdigest()[:20]
        _, new = _emit(con, "-", "baseline.drop", payload=payload,
                       idempotency_key=drop_key)
        inserted["drops"] += int(new)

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
