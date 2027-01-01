import pathlib
import sqlite3
import threading

import pytest

from swarm.core import state_store as ss


def _open(tmp_path, name="state.sqlite"):
    return ss.open_store(tmp_path / name)


def test_open_sets_wal_full_sync_and_schema(tmp_path):
    con = _open(tmp_path)
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 2
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"job_events", "job_state", "landing_state", "drops"} <= tables
        cols = lambda t: [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        assert cols("job_events") == ["seq", "ts", "job_id", "lane", "kind", "payload", "idempotency_key"]
        assert cols("job_state") == ["job_id", "lane", "status", "step", "updated_at", "seq"]
        assert cols("landing_state") == ["repo", "branch", "state", "sha", "updated_at", "seq"]
        assert cols("drops") == ["branch", "why", "successor", "ts"]
    finally:
        con.close()


def test_emit_updates_projections_and_query_since(tmp_path):
    con = _open(tmp_path)
    try:
        s1 = ss.emit_event(con, "j1", "start", lane="free", payload={"step": "run"})
        s2 = ss.emit_event(con, "j1", "note", lane="free", payload={"status": "running"})
        s3 = ss.emit_event(con, "j1", "ok", lane="free", payload={"step": "done"})
        s4 = ss.emit_event(con, "-", "landing", payload={
            "repo": "repo-a", "branch": "lane/j1-swarm", "state": "READY", "sha": "abc123"})
        s5 = ss.emit_event(con, "-", "drop", payload={
            "branch": "lane/j2-swarm", "why": "rejected", "successor": "j3"})
        assert [s1, s2, s3, s4, s5] == [1, 2, 3, 4, 5]

        job = con.execute("SELECT lane,status,step,seq FROM job_state WHERE job_id='j1'").fetchone()
        assert job == ("free", "ok", "done", s3)
        land = con.execute("SELECT state,sha,seq FROM landing_state WHERE repo='repo-a'").fetchone()
        assert land == ("READY", "abc123", s4)
        drop = con.execute("SELECT why,successor,ts FROM drops WHERE branch='lane/j2-swarm'").fetchone()
        assert drop[0] == "rejected" and drop[1] == "j3" and drop[2]

        events = ss.query_events(con, since_seq=0, limit=10)
        assert [e["seq"] for e in events] == [1, 2, 3, 4, 5]
        assert events[0]["payload"] == {"step": "run"}
        assert events[3]["payload"]["branch"] == "lane/j1-swarm"
        after = ss.query_events(con, since_seq=s2, limit=10)
        assert [e["seq"] for e in after] == [s3, s4, s5]
        assert len(ss.query_events(con, since_seq=0, limit=2)) == 2
    finally:
        con.close()


def test_snapshot_reports_counts_max_seq_and_active_jobs(tmp_path):
    con = _open(tmp_path)
    try:
        ss.emit_event(con, "a", "start", lane="free", idempotency_key="a-start")
        ss.emit_event(con, "b", "start", lane="deep")
        ss.emit_event(con, "b", "fail", lane="deep", payload={"status": "fail"})
        ss.emit_event(con, "-", "landing", payload={
            "repo": "r", "branch": "lane/a-swarm", "state": "READY", "sha": "1"})
        ss.emit_event(con, "-", "landing", payload={
            "repo": "r", "branch": "lane/b-swarm", "state": "merged", "sha": "2"})
        snap = ss.snapshot(con)
        assert snap["max_seq"] == 5
        assert snap["counts"] == {"events": 5, "jobs": 2, "landing": 2, "drops": 0}
        assert [j["job_id"] for j in snap["active_jobs"]] == ["a"]
        assert snap["active_jobs"][0]["lane"] == "free"
        assert len(snap["landing"]) == 2
        assert snap["landing_counts"] == {"READY": 1, "merged": 1}
    finally:
        con.close()


def test_idempotency_key_is_exactly_once_and_keeps_projection(tmp_path):
    con = _open(tmp_path)
    try:
        first = ss.emit_event(con, "j", "start", lane="free",
                              payload={"step": "one", "status": "running"},
                              idempotency_key="key-1")
        again = ss.emit_event(con, "j", "ok", lane="other",
                              payload={"step": "two", "status": "ok"},
                              idempotency_key="key-1")
        assert again == first
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == 1
        assert con.execute("SELECT status, step, lane, seq FROM job_state").fetchone() == (
            "running", "one", "free", first)
        # NULL keys are not deduplicated against each other
        a = ss.emit_event(con, "k", "note")
        b = ss.emit_event(con, "k", "note")
        assert b > a
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == 3
        # idempotent landing/drop events leave projections unchanged too
        l1 = ss.emit_event(con, "-", "landing",
                           payload={"repo": "r", "branch": "b", "state": "READY"},
                           idempotency_key="L")
        ss.emit_event(con, "-", "landing",
                      payload={"repo": "r", "branch": "b", "state": "merged"},
                      idempotency_key="L") == l1
        assert con.execute("SELECT state FROM landing_state").fetchone()[0] == "READY"
    finally:
        con.close()


def test_readonly_open_uses_mode_ro_and_refuses_writes(tmp_path):
    path = tmp_path / "state.sqlite"
    con = ss.open_store(path)
    ss.emit_event(con, "j", "start", lane="free", idempotency_key="k")
    con.close()

    ro = ss.open_store(path, readonly=True)
    try:
        assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
        assert ro.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert len(ss.query_events(ro)) == 1
        with pytest.raises(sqlite3.OperationalError):
            ss.emit_event(ro, "j", "ok", idempotency_key="ro")
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO drops(branch, why, successor, ts) VALUES('b','w','s','t')")
        assert ro.execute("SELECT count(*) FROM job_events").fetchone()[0] == 1
    finally:
        ro.close()


def test_wal_concurrent_writers_serialize_events_and_projections(tmp_path):
    path = tmp_path / "state.sqlite"
    ss.open_store(path).close()
    threads = 4
    per = 10
    errors = []

    def worker(n):
        try:
            con = ss.open_store(path)
            try:
                for i in range(per):
                    ss.emit_event(con, f"job-{n}-{i}", "start", lane=f"lane{n}",
                                  idempotency_key=f"{n}:{i}")
                    # duplicate key from a competing writer must not add an event
                    if i % 3 == 0:
                        ss.emit_event(con, "shared", "note",
                                      idempotency_key=f"shared:{n}:{i}")
            finally:
                con.close()
        except Exception as exc:  # pragma: no cover - assertion reports it
            errors.append(exc)

    ts = [threading.Thread(target=worker, args=(n,)) for n in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert errors == []
    con = ss.open_store(path)
    try:
        expected = threads * per + sum(1 for n in range(threads) for i in range(per) if i % 3 == 0)
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == expected
        assert con.execute("SELECT count(DISTINCT seq) FROM job_events").fetchone()[0] == expected
        assert con.execute("SELECT count(*) FROM job_state WHERE job_id LIKE 'job-%'").fetchone()[0] == threads * per
        assert con.execute("SELECT max(seq) FROM job_events").fetchone()[0] == expected
        assert ss.snapshot(con)["max_seq"] == expected
    finally:
        con.close()


def test_wal_concurrent_same_idempotency_key_only_one_event(tmp_path):
    path = tmp_path / "state.sqlite"
    ss.open_store(path).close()
    seqs = []
    errors = []

    def worker():
        try:
            con = ss.open_store(path)
            try:
                seqs.append(ss.emit_event(con, "j", "start", lane="free",
                                          idempotency_key="same-key"))
            finally:
                con.close()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    ts = [threading.Thread(target=worker) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errors == []
    assert len(set(seqs)) == 1
    con = ss.open_store(path)
    try:
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM job_state").fetchone()[0] == 1
    finally:
        con.close()


def _swarm_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "STATUS.tsv").write_text(
        "2026-12-27T10:00Z\tfree\tj1\tstart\tbegin\n"
        "2026-12-27T10:05Z\tfree\tj1\tok\tall good\n"
        "2026-12-27T10:01Z\tdeep\tj2\tstart\tbegin\n"
        "2026-12-27T10:02Z\tdeep\tj2\tfail rc=1\tboom\n"
        "2026-12-27T10:03Z\tfree\tj3\tstart\tbegin\n"
    )
    (root / "dropped.tsv").write_text(
        "lane/old-swarm\trejected: no value\tj4\n"
        "lane/gone-swarm\tsuperseded-by:j5\tj5\n"
        "-\tplaceholder\n"
    )
    for place, name, lane in (("queue", "j3", "any"), ("taken", "j4", "free"),
                              ("done", "j5", "deep"), ("done", "j6", "free")):
        (root / place).mkdir(exist_ok=True)
        (root / place / f"{name}.md").write_text(f"cwd: /tmp\nlane: {lane}\ndo it\n")
    return root


def test_import_baseline_reads_status_drops_and_brief_dirs(tmp_path):
    root = _swarm_root(tmp_path)
    con = _open(tmp_path)
    try:
        stats = ss.import_baseline(con, root)
        assert stats == {"status": 3, "drops": 2, "briefs": 3}
        states = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT job_id, lane, status FROM job_state")}
        assert states["j1"] == ("free", "ok")
        assert states["j2"] == ("deep", "fail rc=1")
        assert states["j3"] == ("free", "start")
        # queue brief for j3 does not overwrite its status row; ids only in folders are imported
        assert states["j4"] == ("free", "taken")
        assert states["j5"] == ("deep", "done")
        assert states["j6"] == ("free", "done")
        drops = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT branch, why, successor FROM drops")}
        assert drops == {
            "lane/old-swarm": ("rejected: no value", "j4"),
            "lane/gone-swarm": ("superseded-by:j5", "j5"),
        }
        n = con.execute("SELECT count(*) FROM job_events").fetchone()[0]
        assert n == 8

        again = ss.import_baseline(con, root)
        assert again == {"status": 0, "drops": 0, "briefs": 0}
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == n
        assert con.execute("SELECT count(*) FROM job_state").fetchone()[0] == 6
    finally:
        con.close()


def test_import_baseline_tolerates_empty_root(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    con = _open(tmp_path)
    try:
        assert ss.import_baseline(con, root) == {"status": 0, "drops": 0, "briefs": 0}
        assert ss.snapshot(con)["max_seq"] == 0
    finally:
        con.close()


def test_migration_keeps_existing_dropped_rows_and_append_mirrors_file(tmp_path):
    from swarm.core import history
    existing = (
        "lane/old-swarm\trejected: stale\tj4\n"
        "lane/gone-swarm\tsuperseded-by:j5\tj5\n"
        "-\tplaceholder\n"
    )
    (tmp_path / "dropped.tsv").write_text(existing)

    con = ss.open_root(tmp_path)
    try:
        drops = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT branch, why, successor FROM drops")}
        assert drops == {
            "lane/old-swarm": ("rejected: stale", "j4"),
            "lane/gone-swarm": ("superseded-by:j5", "j5"),
        }
        assert ss.migrate_dropped(con, tmp_path) == 0
    finally:
        con.close()

    history.append_dropped(tmp_path, ["lane/new\tbranch"], "operator: no\nsplit")
    lines = (tmp_path / "dropped.tsv").read_text().splitlines()
    assert len(lines) == 4
    assert lines[-1] == "lane/new branch\toperator: no split\t"

    con = ss.open_store(ss.store_path(tmp_path))
    try:
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == 3
        drops = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT branch, why, successor FROM drops")}
        assert drops["lane/old-swarm"] == ("rejected: stale", "j4")
        assert drops["lane/gone-swarm"] == ("superseded-by:j5", "j5")
        assert drops["lane/new branch"] == ("operator: no split", "")
        assert ss.migrate_dropped(con, tmp_path) == 0
    finally:
        con.close()


def test_concurrent_dropped_writers_keep_file_and_store_complete(tmp_path):
    import pathlib
    import subprocess
    import sys
    src = pathlib.Path(__file__).resolve().parents[1] / "src"
    (tmp_path / "dropped.tsv").write_text("lane/pre-swarm\toperator: old\t\n")
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from swarm.core import history\n"
        "root, n = sys.argv[2], int(sys.argv[3])\n"
        "for i in range(20):\n"
        "    history.append_dropped(root, [f'lane/w{n}-{i}-swarm'],"
        " f'rejected:tests-fail\\tbad\\nline {i}')\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, str(src), str(tmp_path), str(n)])
             for n in range(4)]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    lines = (tmp_path / "dropped.tsv").read_text().splitlines()
    assert len(lines) == 81
    for line in lines:
        cells = line.split("\t")
        assert len(cells) == 3, line
        assert "\n" not in line and "\r" not in line

    con = ss.open_store(ss.store_path(tmp_path))
    try:
        drops = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT branch, why, successor FROM drops")}
        expected = {"lane/pre-swarm"} | {
            f"lane/w{n}-{i}-swarm" for n in range(4) for i in range(20)}
        assert set(drops) == expected
        assert drops["lane/pre-swarm"] == ("operator: old", "")
        for n in range(4):
            for i in range(20):
                branch = f"lane/w{n}-{i}-swarm"
                assert drops[branch] == (f"rejected:tests-fail bad line {i}", "")
        events = con.execute(
            "SELECT count(*) FROM job_events WHERE kind IN ('drop','baseline.drop')"
        ).fetchone()[0]
        assert events == 81
        assert ss.migrate_dropped(con, tmp_path) == 0
    finally:
        con.close()


def test_open_root_migrates_status_rows_idempotently_and_append_mirrors_file(tmp_path):
    from swarm.core import history
    existing = (
        "2026-12-27T10:00Z\tfree\tj1\tstart\tbegin\n"
        "2026-12-27T10:05Z\tfree\tj1\tok\tall good\n"
        "2026-12-27T10:01Z\tdeep\tj2\tstart\tbegin\n"
    )
    (tmp_path / "STATUS.tsv").write_text(existing)

    con = ss.open_root(tmp_path)
    try:
        states = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT job_id, lane, status FROM job_state")}
        assert states == {"j1": ("free", "ok"), "j2": ("deep", "start")}
        assert con.execute("SELECT count(*) FROM job_events WHERE kind='baseline.status'").fetchone()[0] == 3
        assert ss.migrate_status(con, tmp_path) == 0
    finally:
        con.close()

    history.append(history.status_file(tmp_path), "2026-12-27T10:06Z", "j1", "free", "ok", "again")
    lines = (tmp_path / "STATUS.tsv").read_text().splitlines()
    assert len(lines) == 4
    assert lines[-1] == "2026-12-27T10:06Z\tfree\tj1\tok\tagain"

    con = ss.open_root(tmp_path)
    try:
        assert con.execute("SELECT count(*) FROM job_events WHERE kind IN ('status','baseline.status')").fetchone()[0] == 4
        assert con.execute("SELECT status FROM job_state WHERE job_id='j1'").fetchone()[0] == "ok"
        assert ss.migrate_status(con, tmp_path) == 0
    finally:
        con.close()


def test_append_status_retry_after_store_commit_writes_mirror_once(tmp_path):
    from swarm.core import history
    first = "2026-12-27T10:00Z\tfree\tj1\tstart\tbegin"
    (tmp_path / "STATUS.tsv").write_text(first + "\n")
    con = ss.open_store(ss.store_path(tmp_path))
    try:
        ss.emit_event(con, "j1", "baseline.status", lane="free",
                      payload={"legacy": "status", "ts": "2026-12-27T10:00Z",
                               "status": "start", "detail": "begin", "raw": first},
                      idempotency_key=ss._status_key(0, first))
    finally:
        con.close()

    line = history.append(history.status_file(tmp_path), "2026-12-27T10:01Z", "j2", "free", "start", "begin")
    history.append(history.status_file(tmp_path), "2026-12-27T10:01Z", "j2", "free", "start", "begin")
    assert len((tmp_path / "STATUS.tsv").read_text().splitlines()) == 3
    con = ss.open_store(ss.store_path(tmp_path))
    try:
        assert con.execute("SELECT count(*) FROM job_events WHERE kind IN ('status','baseline.status')").fetchone()[0] == 3
    finally:
        con.close()


def test_concurrent_status_writers_keep_file_and_store_complete(tmp_path):
    import pathlib
    import subprocess
    import sys
    src = pathlib.Path(__file__).resolve().parents[1] / "src"
    (tmp_path / "STATUS.tsv").write_text("2026-12-27T09:00Z\tfree\tpre\tok\told\n")
    code = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from swarm.core import history\n"
        "root, n = sys.argv[2], int(sys.argv[3])\n"
        "for i in range(20):\n"
        "    history.append(history.status_file(root), '2026-12-27T10:00Z',"
        " f'w{n}-{i}', 'free', 'ok', 'done\\tgood\\nline')\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, str(src), str(tmp_path), str(n)])
             for n in range(4)]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    lines = (tmp_path / "STATUS.tsv").read_text().splitlines()
    assert len(lines) == 81
    for line in lines:
        assert len(line.split("\t")) == 5, line
        assert "\n" not in line and "\r" not in line

    con = ss.open_store(ss.store_path(tmp_path))
    try:
        rows = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT job_id, lane, status FROM job_state")}
        assert len(rows) == 81
        assert rows["pre"] == ("free", "ok")
        for n in range(4):
            for i in range(20):
                assert rows[f"w{n}-{i}"] == ("free", "ok")
        assert con.execute("SELECT count(*) FROM job_events").fetchone()[0] == 81
        assert ss.migrate_status(con, tmp_path) == 0
    finally:
        con.close()


def test_open_root_migrates_ready_rows_and_record_ready_updates_projection(tmp_path):
    (tmp_path / "LAND_READY.tsv").write_text(
        "repo-a\tlane/j1-swarm\t2\tland\tnone\tREADY\t\t/repos/repo-a\tj1\n"
        "repo-b\tlane/j2-swarm\t1\tnone\tnone\t\twarning: drop verdict also present\t/repos/repo-b\tj2\n"
        "# held (nothing may land): 1\n"
    )
    con = ss.open_root(tmp_path)
    try:
        rows = {r[0]: (r[1], r[2]) for r in con.execute(
            "SELECT branch, repo, state FROM landing_state")}
        assert rows == {"lane/j1-swarm": ("repo-a", "READY"),
                        "lane/j2-swarm": ("repo-b", "")}
        assert ss.migrate_ready(con, tmp_path) == 0
    finally:
        con.close()

    new_text = "repo-a\tlane/j1-swarm\t2\tland\tnone\tREADY\t\t/repos/repo-a\tj1\n"
    assert ss.record_ready(tmp_path, new_text) == 0   # same row already imported: no duplicate event
    con = ss.open_store(ss.store_path(tmp_path))
    try:
        assert con.execute("SELECT count(*) FROM job_events WHERE kind='landing.ready'").fetchone()[0] == 2
    finally:
        con.close()


def test_open_root_migrates_train_rows_and_record_train_dedups_unchanged(tmp_path):
    import json
    data = {"branches": {
        "lane/j1-swarm": {"state": "merged", "repo": "/repos/repo-a", "sha": "abc123", "note": "merged"},
        "lane/j2-swarm": {"state": "tested", "repo": "/repos/repo-b"},
    }}
    (tmp_path / "train.json").write_text(json.dumps(data))
    con = ss.open_root(tmp_path)
    try:
        rows = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
            "SELECT branch, repo, state, sha FROM landing_state")}
        assert rows == {"lane/j1-swarm": ("/repos/repo-a", "merged", "abc123"),
                        "lane/j2-swarm": ("/repos/repo-b", "tested", "")}
        assert ss.migrate_train(con, tmp_path) == 0
    finally:
        con.close()

    assert ss.record_train(tmp_path, data) == 0
    changed = {"branches": {"lane/j1-swarm": {"state": "merged", "repo": "/repos/repo-a",
                                              "sha": "abc123", "note": "merged +1"}}}
    assert ss.record_train(tmp_path, changed) == 1
    con = ss.open_store(ss.store_path(tmp_path))
    try:
        assert con.execute("SELECT count(*) FROM job_events WHERE kind='landing.train'").fetchone()[0] == 3
    finally:
        con.close()
