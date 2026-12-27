"""A scan's written VERDICT sits in its log; live ingest must read it, as it does for reviews."""
import datetime as dt

from swarm.core import telemetry as T


def _outcome(tmp_path, monkeypatch, log, brief="cwd: /w/repo\nlane: any\nScan the logs and report.\n", job="s1", det=""):
    for n in ("done", "taken", "queue", "out", "work"): (tmp_path / n).mkdir(exist_ok=True)
    (tmp_path / "done" / f"{job}.md").write_text(brief)
    (tmp_path / "out" / f"{job}.free.log").write_text(log)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    return T.outcome(job, "free", "ok", det, now, now, [])


def test_scan_verdict_in_log_counts_as_success(tmp_path, monkeypatch):
    o = _outcome(tmp_path, monkeypatch, "read 3 files\nVERDICT: two findings\n")
    assert o["btype"] == "scan" and o["success"] == 1, o


def test_scan_without_verdict_is_still_unsuccessful(tmp_path, monkeypatch):
    assert _outcome(tmp_path, monkeypatch, "read 3 files\n")["success"] == 0


def test_backfill_reads_the_scan_log_too(tmp_path, monkeypatch):
    import sqlite3
    for n in ("done", "taken", "queue", "out"): (tmp_path / n).mkdir()
    (tmp_path / "out" / "s1.free.log").write_text("VERDICT: two findings\n")
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE jobs (id, job, lane, kind, brief_type, ok, fail_cause, success)")
    con.execute("INSERT INTO jobs VALUES (1, 's1', 'free', 'work', 'scan', 1, NULL, NULL)")
    from swarm.core import telemetry_ingest as I
    I._backfill_success(con)
    assert con.execute("SELECT success FROM jobs").fetchone()[0] == 1


def test_unclassified_ok_failures_get_their_missing_deliverable_cause(tmp_path, monkeypatch):
    scan = _outcome(tmp_path, monkeypatch, "read 3 files\n")
    assert scan["success"] == 0 and scan["fail_cause"] == "missing_report", scan
    review = _outcome(tmp_path, monkeypatch, "read the diff\n",
                      brief="cwd: /w/repo\nlane: any\nReview the diff.\n", job="w1")
    assert review["btype"] == "review" and review["fail_cause"] == "missing_verdict", review
    wrong = _outcome(tmp_path, monkeypatch, "wrong model\n",
                     brief="cwd: /w/repo\nlane: any\nDesign the schema, propose options.\n", job="p1", det="no-change")
    assert wrong["btype"] == "plan" and wrong["fail_cause"] == "wrong_model", wrong


def test_work_review_that_committed_a_fix_counts_as_success_rv_still_needs_a_verdict(tmp_path, monkeypatch):
    fixed = _outcome(tmp_path, monkeypatch, "fixed and committed\n",
                     brief="cwd: /w/repo\nlane: any\nReview the diff and fix every bug.\n", job="w2", det="commits=1 sha=abc")
    assert fixed["success"] == 1 and fixed["fail_cause"] is None, fixed
    rv = _outcome(tmp_path, monkeypatch, "review without a verdict\n",
                  brief="cwd: /w/repo\nlane: any\nReview the diff.\n", job="rv-w2", det="commits=1 sha=abc")
    assert rv["success"] == 0 and rv["fail_cause"] == "missing_verdict", rv
