"""Task store: one row per task, its attempts and the messages sent about it, in the unified SQLite db."""
import functools
import re
import sqlite3
import time
from datetime import datetime, timezone

# Every public id folds retry/continuation rounds to its base task (a dated sweep is its own task each day).
ROUND = re.compile(r"(-(?:cont|retry\d*|r\d+|t\d{1,3}|rq\d*|again\d*))+$")


def canonical(task_id):
    """The task row id a brief id belongs to: its retry/continuation rounds (-cont/-retry/-rN/-rq) folded into one task."""
    return ROUND.sub("", str(task_id or ""))


DDL = (
    """
    CREATE TABLE IF NOT EXISTS task(
        id TEXT PRIMARY KEY, ask TEXT, project TEXT, kind TEXT,
        state TEXT NOT NULL, step TEXT NOT NULL, why TEXT, owner TEXT, until TEXT,
        branch TEXT, source_sha TEXT, landed_sha TEXT, replaced_by TEXT,
        created TEXT NOT NULL, changed TEXT NOT NULL)
    """,
    """
    CREATE TABLE IF NOT EXISTS attempt(
        id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL, number INTEGER NOT NULL,
        lane TEXT, model TEXT, where_ran TEXT, start TEXT, end TEXT,
        result TEXT, cause TEXT, receipt_path TEXT)
    """,
    """
    CREATE TABLE IF NOT EXISTS message(
        id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL,
        recipient TEXT NOT NULL, kind TEXT NOT NULL, sent_at TEXT NOT NULL,
        UNIQUE(task, recipient, kind))
    """,
)


def init_schema(conn):
    """Idempotent: creates the three tables, never touches a table that is already there."""
    for ddl in DDL: conn.execute(ddl)


def connect(db_path, timeout=30.0, ro=False, isolation_level=None, schema=True):
    """The one SQLite opener for the unified db and its task rows: WAL and busy_timeout on every writer."""
    if ro: return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=timeout)
    conn = sqlite3.connect(db_path, timeout=timeout, isolation_level=isolation_level); conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    if schema and not ro: conn.execute("PRAGMA foreign_keys=ON"); init_schema(conn)
    return conn


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


_LOCK_BACKOFF = (0.2, 0.5, 1.0)


def _retry_locked(fn):
    """Retry a task write after busy_timeout expires; telemetry's bulk passes can hold the database longer than one timeout."""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        for attempt in range(len(_LOCK_BACKOFF) + 1):
            try: return fn(*args, **kwargs)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() or attempt == len(_LOCK_BACKOFF): raise
                time.sleep(_LOCK_BACKOFF[attempt])
    return wrapped


def _update(db_path, task_id, sets, params):
    _write(db_path, [("UPDATE task SET " + ", ".join(sets) + " WHERE id=?", [*params, task_id])])
    return True


def _row(conn, sql, params=()):
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description] if cur.description else []
    row = cur.fetchone()
    return None if row is None else dict(zip(cols, row))


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _write(db_path, statements):
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for sql, params in statements:
            conn.execute(sql, params)
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _exists(db_path, task_id):
    conn = connect(db_path)
    try:
        return _row(conn, "SELECT id FROM task WHERE id=?", (task_id,)) is not None
    finally:
        conn.close()


@_retry_locked
def open_task(db_path, task_id, *, project, kind="build", ask=None, owner=None, branch=None,
              step="queued"):
    """Open a task, or reopen it when it was closed; True when the row is new."""
    task_id = canonical(task_id)
    conn = connect(db_path)
    try:
        row = _row(conn, "SELECT state FROM task WHERE id=?", (task_id,))
    finally:
        conn.close()
    now = _now()
    if row is not None:
        if row["state"] != "open":   # a retry or follow-up of closed work is open work again; the landed SHAs stay as history
            _write(db_path, [("UPDATE task SET state='open', step=?, why='reopened', branch=COALESCE(?, branch), changed=? WHERE id=?",
                              (step, branch, now, task_id))])
        return False
    _write(db_path, [
        ("INSERT INTO task(id, ask, project, kind, state, step, why, owner, until, branch,"
         " source_sha, landed_sha, replaced_by, created, changed)"
         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (task_id, ask, project, kind, "open", step, None, owner, None, branch,
          None, None, None, now, now)),
    ])
    return True


@_retry_locked
def set_step(db_path, task_id, step, *, why=None, until=None, owner=None):
    """Move a task to another step (done and cancelled close it)."""
    task_id = canonical(task_id)
    conn = connect(db_path)
    try: row = _row(conn, "SELECT state FROM task WHERE id=?", (task_id,))
    finally: conn.close()
    if row is None: return False
    if row["state"] in ("landed", "archived"): return True
    now = _now()
    sets, params = ["step=?", "state=?", "changed=?"], [step, "closed" if step in ("done", "cancelled") else "open", now]
    if why is not None: sets.append("why=?"); params.append(why)
    if until is not None: sets.append("until=?"); params.append(until)
    if owner is not None: sets.append("owner=?"); params.append(owner)
    return _update(db_path, task_id, sets, params)


@_retry_locked
def land_task(db_path, task_id, *, source_sha, landed_sha, branch=None):
    """Land a task: state landed, step merged, source branch and both SHAs recorded in the same step."""
    task_id = canonical(task_id)
    if not _exists(db_path, task_id):
        return False
    now = _now()
    sets, params = ["state='landed'", "step='merged'", "source_sha=?", "landed_sha=?", "changed=?"], [source_sha, landed_sha, now]
    if branch:
        sets.append("branch=coalesce(nullif(?,''), branch)"); params.append(branch)
    return _update(db_path, task_id, sets, params)


@_retry_locked
def archive_task(db_path, task_id, *, why, replaced_by=None):
    """Archive a task with its reason (landed work stays landed)."""
    task_id = canonical(task_id)
    if not _exists(db_path, task_id):
        return False
    now = _now()
    sets, params = ["step=CASE state WHEN 'landed' THEN step ELSE 'archived' END", "state=CASE state WHEN 'landed' THEN state ELSE 'archived' END", "why=?", "changed=?"], [why, now]
    if replaced_by is not None: sets.append("replaced_by=?"); params.append(replaced_by)
    return _update(db_path, task_id, sets, params)


def close_gone(db_path, alive, *, quiet_min=60, now=None):
    """Close open tasks that wait for a run but have no brief left ('alive': brief ids still queued, held or running).
    Returns the ids whose last run left no result: a restart or a crash lost them."""
    alive, lost = {canonical(x) for x in alive}, []
    cutoff = datetime.fromtimestamp((now or time.time()) - quiet_min * 60, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    conn = connect(db_path)
    try:
        for row in _rows(conn, "SELECT id, step, changed FROM task WHERE state='open' AND step IN ('queued','running') AND changed < ?", (cutoff,)):
            if row["id"] in alive: continue
            why = "the run left no result" if row["step"] == "running" else "no brief left"
            done = conn.execute("UPDATE task SET state='closed', step='ended', why=?, changed=? WHERE id=? AND step=? AND changed=?",
                                (why, _now(), row["id"], row["step"], row["changed"]))   # a run that starts meanwhile keeps its row
            if done.rowcount and row["step"] == "running": lost.append(row["id"])
    finally:
        conn.close()
    return lost


@_retry_locked
def record_attempt(db_path, task_id, number=None, *, lane=None, model=None, where_ran=None,
                   start=None, end=None, result=None, cause=None, receipt_path=None):
    """One attempt row; number defaults to the task's next attempt; returns its id."""
    task_id = canonical(task_id)
    conn = connect(db_path)
    try:
        if number is None:
            row = _row(conn, "SELECT count(*) AS n FROM attempt WHERE task=?", (task_id,)); number = (int(row["n"]) if row else 0) + 1
        cur = conn.execute(
            "INSERT INTO attempt(task, number, lane, model, where_ran, start, end, result, cause, receipt_path)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, number, lane, model, where_ran, start, end, result, cause, receipt_path))
        return cur.lastrowid
    finally:
        conn.close()


def get_task(db_path, task_id):
    task_id = canonical(task_id)
    conn = connect(db_path)
    try:
        return _row(conn, "SELECT * FROM task WHERE id=?", (task_id,))
    finally:
        conn.close()


def find_tasks(db_path, *, project=None, state=None, step=None):
    conn = connect(db_path)
    try:
        clauses, params = [], []
        if project is not None: clauses.append("project=?"); params.append(project)
        if state is not None: clauses.append("state=?"); params.append(state)
        if step is not None: clauses.append("step=?"); params.append(step)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return _rows(conn, "SELECT * FROM task" + where + " ORDER BY created, id", params)
    finally:
        conn.close()
