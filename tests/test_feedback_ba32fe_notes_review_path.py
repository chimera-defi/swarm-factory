"""BA32FE papercut: a lane-less note row such as "task row skipped: database is locked" must not shadow the
verdict in wait/status, and `swarm show` must print the review file path.
Run: python3 -m pytest tests/test_feedback_ba32fe_notes_review_path.py -q
"""
import json

from swarm.addons import views
from swarm.core import history as H, notify


def _ledger(tmp_path):
    (tmp_path / "STATUS.tsv").write_text(
        "10:41Z\tdevinhaiku\thero-review-1228\tstart\t-\t0s\t-\t2026-12-28T10:41Z\n"
        "10:43Z\tdevinhaiku\thero-review-1228\tok\tcommits=1 sha=ab86509\t142s\tlog\t2026-12-28T10:43Z\n"
        "10:44Z\t-\thero-review-1228\ttask row skipped\tOperationalError: database is locked\t2026-12-28T10:44Z\n")
    H._CACHE.clear()


def test_locked_db_note_does_not_replace_verdict_in_status_and_wait(tmp_path):
    _ledger(tmp_path)
    row = H.latest_rows_all(tmp_path)["hero-review-1228"]
    assert row[3] == "ok" and "commits=1" in row[4], row
    assert H.final_row(tmp_path, "hero-review-1228")[3] == "ok"
    wr = notify.wait_rows(tmp_path, ["hero-review-1228"], lambda tid: None)
    assert wr[0]["state"] == "ok" and wr[0]["verdict"] == "ok", wr


def test_note_only_job_still_shows_its_note(tmp_path):
    (tmp_path / "STATUS.tsv").write_text(
        "10:44Z\t-\tj-bad\ttask row skipped\tOperationalError: database is locked\t2026-12-28T10:44Z\n")
    H._CACHE.clear()
    assert H.latest_rows_all(tmp_path)["j-bad"][3] == "task row skipped"
    assert H.final_row(tmp_path, "j-bad")[3] == "task row skipped"


def test_show_prints_report_file_path_and_verdict(tmp_path, capsys):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "rv-hero-review-1228.md").write_text("VERDICT: land\n")
    H._CACHE.clear()
    views.job_show(tmp_path, "hero-review-1228", "done", None, {"lane": "any"}, lambda *a: "")
    out = capsys.readouterr().out
    assert "VERDICT: land" in out and "reports/rv-hero-review-1228.md" in out, out


def test_show_falls_back_to_receipt_review_file_path(tmp_path, capsys):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "hero-review-1228.json").write_text(json.dumps(
        {"task": "hero-review-1228", "files_changed": ["REVIEW-hero-review-1228.md"]}))
    H._CACHE.clear()
    views.job_show(tmp_path, "hero-review-1228", "done", None, {"lane": "any"}, lambda *a: "")
    out = capsys.readouterr().out
    assert "REVIEW-hero-review-1228.md" in out, out


def test_lane_less_dispositions_still_win_over_earlier_real_rows(tmp_path):
    (tmp_path / "STATUS.tsv").write_text(
        "10:00Z\tdevinhaiku\tj1\tstart\t-\t0s\t-\t2026-12-28T10:00Z\n"
        "10:01Z\t-\tj1\tskipped\tno diff against its base\t0s\t-\t2026-12-28T10:01Z\n"
        "10:02Z\tdevinhaiku\tj2\tok\tcommits=1\t5s\t-\t2026-12-28T10:02Z\n"
        "10:03Z\t-\tj2\tdropped\toperator: held back\t0s\t-\t2026-12-28T10:03Z\n"
        "10:04Z\tdevinhaiku\tj3\tok\tcommits=1\t5s\t-\t2026-12-28T10:04Z\n"
        "10:05Z\t-\tj3\tarchived\told\t0s\t-\t2026-12-28T10:05Z\n")
    H._CACHE.clear()
    rows = H.latest_rows_all(tmp_path)
    assert rows["j1"][3] == "skipped" and rows["j2"][3] == "dropped" and rows["j3"][3] == "archived"
    assert H.final_row(tmp_path, "j1")[3] == "skipped"
    assert H.final_row(tmp_path, "j2")[3] == "dropped"
    assert H.final_row(tmp_path, "j3")[3] == "archived"
