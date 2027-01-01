# merged from test_telemetry_write_locks_1228.py
"""telemetry writers must not hold SQLite's write lock across file, git or subprocess I/O."""
import datetime as dt
import fcntl
import json
import sqlite3

from swarm.core import telemetry as T
from swarm.core import telemetry_ingest as ingest
from swarm.core import telemetry_host as host
from swarm.core import task
from swarm.core.landing import after


def test_ingest_itself_skips_while_the_ingest_lock_is_held(tmp_path, monkeypatch):
    """Ops ticks and report reads both call ingest(): the lock lives there, not only in ready()."""
    monkeypatch.setattr(T, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(ingest, "_ingest_unlocked", lambda *a, **k: calls.append("ingest") or 7)
    lock = open(tmp_path / ingest.LOCK, "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert ingest.ingest() == 0
        assert calls == []
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    assert ingest.ingest() == 7
    assert calls == ["ingest"]


SAMPLE_SAR = """Linux 6.1.0 (buildhost) \t12/26/2026 \t_x86_64_\t(8 CPU)

10:10:01 AM     runq-sz  plist-sz   ldavg-1   ldavg-5  ldavg-15   blocked
10:10:01 AM           1        10      0.50      0.40      0.30         0

10:10:01 AM     CPU     %user     %nice   %system   %iowait    %steal     %idle
10:10:01 AM     all      5.00      0.00      2.00      1.00      0.00     92.00

10:10:01 AM kbmemfree   kbavail kbmemused  %memused kbbuffers  kbcached  kbcommit   %commit
10:10:01 AM      1000      2000      3000     25.00         0         0         0         0

10:10:01 AM       DEV       tps     rkB/s     wkB/s   areq-sz    aqu-sz     await     svctm     %util
10:10:01 AM       sda      5.00      0.00      0.00      0.00      0.00      0.00      0.00     10.00

10:10:01 AM FILESYSTEM       MBfsfree       MBfsused    %fsused        %ufsused
10:10:01 AM   /dev/sda1      1000        3000     75.00     80.00
"""


def test_host_ingest_never_runs_sar_with_a_write_transaction_open(tmp_path):
    """The second sar file is the probe: old code had already inserted the first file's rows uncommitted."""
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("CREATE TABLE host_meter (host TEXT, ts TEXT, load1 REAL, load5 REAL, load15 REAL, cpu_pct REAL, mem_pct REAL, disk_pct REAL, disk_io_pct REAL, slots_used INTEGER, source TEXT, PRIMARY KEY (host, ts))")
    con.execute("CREATE TABLE jobs (started TEXT, ended TEXT)")
    sar = tmp_path / "sysstat"
    sar.mkdir()
    (sar / "sa25").write_text("")
    (sar / "sa26").write_text("")
    in_write_tx = []

    def runner(args):
        in_write_tx.append(con.in_transaction)
        return SAMPLE_SAR

    try:
        host.ingest(con, now=dt.datetime(2026, 12, 26, 12, tzinfo=dt.timezone.utc), sar_dir=sar, runner=runner)
    finally:
        con.close()
    assert in_write_tx and not any(in_write_tx), "sar subprocesses ran while host_meter writes were uncommitted"


def test_after_landing_fill_never_reads_git_with_a_write_transaction_open(tmp_path, monkeypatch):
    """Collect after-landing updates first; a later repo's git log must not run under earlier UPDATEs."""
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, merge_sha TEXT, job_row_id TEXT, ts TEXT, outcome TEXT, reverted_sha TEXT, repaired_brief TEXT, repaired_ts TEXT, asked_again_ts TEXT)")
    con.execute("CREATE TABLE jobs (id TEXT, job TEXT, brief_id TEXT, ask_id TEXT, started TEXT, queued TEXT, ended TEXT)")
    for i in (1, 2):
        con.execute("INSERT INTO lands VALUES (?,?,?,NULL,?,NULL,NULL,NULL,NULL,NULL)",
                    (f"bf-{i}", str(tmp_path / f"repo{i}" / ".git"), f"m{i}", f"2026-12-20T10:0{i}Z"))
    con.commit()
    in_write_tx = []

    def fake_reverters(repo, root, cache):
        in_write_tx.append(con.in_transaction)
        return {"m1": "r1", "m2": "r2"}

    monkeypatch.setattr(after, "_reverters", fake_reverters)
    try:
        after.fill_after_lands(con, root=tmp_path)
    finally:
        con.close()
    assert len(in_write_tx) == 2 and not any(in_write_tx), "a repo git read ran while lands writes were uncommitted"


def test_late_ingest_fillers_do_not_run_under_credit_or_rollup_writes(tmp_path, monkeypatch):
    """credit_lands/rollup_day write; fill_live and box_fill then read git/STATUS. Commit between those phases."""
    monkeypatch.setattr(T, "ROOT", tmp_path)
    lanes = {"fw": {"billing": "plan", "model": "test/model"}}
    states = []

    def credit(con, **kw):
        con.execute("INSERT OR IGNORE INTO lane_hist (lane, ts) VALUES (?, ?)", ("credit-probe", "2026-12-28T12:00Z"))
        return 0

    def fill_live(con, root):
        states.append(("live", con.in_transaction))
        return 0

    def rollup(*a, **k):
        con = a[1] if len(a) > 1 else k.get("con")
        con.execute("INSERT OR IGNORE INTO lane_hist (lane, ts) VALUES (?, ?)", ("rollup-probe", "2026-12-28T12:00Z"))
        return 0

    def box_fill(con, now):
        states.append(("box", con.in_transaction))
        return 0

    monkeypatch.setattr(T, "credit_lands", credit)
    monkeypatch.setattr(T, "box_fill", box_fill)
    monkeypatch.setattr(T, "hamster_fill", lambda con: 0)
    monkeypatch.setattr(ingest, "fill_live", fill_live)
    monkeypatch.setattr(ingest, "fill_after_lands", lambda con, root=None: 0)
    monkeypatch.setattr(ingest, "rollup_day", rollup)
    monkeypatch.setattr(ingest, "TOKEN_USAGE", "configured")
    now = dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc)
    assert ingest.ingest(now, lanes, db=tmp_path / "none.db") == 0
    assert states == [("live", False), ("box", False)], states


def test_task_open_retries_a_locked_write(tmp_path, monkeypatch):
    """A task row is critical runner state: one locked attempt is retried instead of writing only a skipped-row note."""
    original = task._write
    calls = []

    def flaky_write(db_path, statements):
        calls.append("write")
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(db_path, statements)

    monkeypatch.setattr(task, "_write", flaky_write)
    assert task.open_task(tmp_path / "telemetry.db", "job-1", project="repo") is True
    assert calls == ["write", "write"]


def test_task_attempt_insert_retries_a_locked_write(tmp_path, monkeypatch):
    """The end-of-job attempt row uses the same retry path as the task state update."""
    calls = []

    class Conn:
        def execute(self, sql, params=()):
            calls.append(sql)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            class Cur:
                lastrowid = 7
            return Cur()

        def close(self):
            pass

    monkeypatch.setattr(task, "connect", lambda *a, **k: Conn())
    assert task.record_attempt(tmp_path / "telemetry.db", "job-1", 1, result="ok") == 7
    assert len(calls) == 2


def test_ingest_retries_a_locked_row_write(tmp_path, monkeypatch):
    """A busy writer at the row's commit does not become the permanent `bad row skipped` loss seen in TELEMETRY.log."""
    root = tmp_path
    for name in ("done", "out"):
        (root / name).mkdir()
    lanes = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 1}}
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (root / "done" / "b1.md").write_text("cwd: /w\nlane: fw\nfix the thing\n")
    (root / "STATUS.tsv").write_text("2026-12-20T11:00Z\tfw\tb1\tstart\n2026-12-20T11:05Z\tfw\tb1\tok\tcommits=1\t300s\tb1.fw.log\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    original, calls = ingest.insert_job, []

    def flaky_insert(*args, **kwargs):
        calls.append("insert")
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(ingest, "insert_job", flaky_insert)
    now = dt.datetime(2026, 12, 20, 12, tzinfo=dt.timezone.utc)
    assert ingest.ingest(now, lanes, db=root / "none.db") == 1
    assert calls == ["insert", "insert"]
    con = T.connect(path=root / "telemetry.db", ro=True)
    try:
        assert con.execute("SELECT job FROM jobs").fetchall() == [("b1",)]
    finally:
        con.close()
