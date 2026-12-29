"""ASKS 916: verdicts written as LAND / Verdict: **LAND** / land <sha> / PASS <sha> / MERGE OK or only in out/<job>.patch count as given; findings, templates and a quoted older verdict in a .box.log stay missing."""
import datetime as dt

import pytest

from swarm.core import telemetry as T


FORMS = [
    "LAND — review committed at `3b5bbfbc555a8c2415b82a5aaa50b36c373729f1` in `review-f4ebc3e.md`.\n",
    "Reviewed at 537caec. Verdict: **LAND** — no shipping bugs found.\n",
    "Report committed: `dd9eb792fba25e52926810372f1a6a28c0ad78e7`. VERDICT: land\n",
    "land 0bc68a8d9946b3413178b4c7562f28679d8aed45\n",
    "fix d72f8717c8: repo paths claimed `~` support but did not expand it; stale REQUIREMENTS duplicates\n",
    "PASS 85fd5c3b91567bf35917b8bad55acf51ef0e5e05\n",
    "MERGE OK, reviewed SHA `1fc56cc51d51775300dc9a0aa8dc782551af1b99`.\n",
]


def _outcome(tmp_path, monkeypatch, log, brief="cwd: /w/repo\nlane: any\nkind: review\nReview the diff and report a verdict.\n", job="rv-s1", det=""):
    for n in ("done", "taken", "queue", "out", "work"): (tmp_path / n).mkdir(exist_ok=True)
    (tmp_path / "done" / f"{job}.md").write_text(brief)
    (tmp_path / "out" / f"{job}.free.log").write_text(log)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    return T.outcome(job, "free", "ok", det, now, now, [])


@pytest.mark.parametrize("log", FORMS)
def test_a_given_verdict_form_is_not_missing_verdict(tmp_path, monkeypatch, log):
    o = _outcome(tmp_path, monkeypatch, log)
    assert o["success"] == 1 and o["fail_cause"] is None, o


@pytest.mark.parametrize("log", FORMS)
def test_has_verdict_reads_each_given_form(log):
    assert T.has_verdict(log)


@pytest.mark.parametrize("log", [
    "Two findings, no recommendation.\n",
    "- src/a.py:12 duplicates the check in src/b.py:30.\n- tests need one more case.\n",
    "Verdict: land | fix | drop\n",
    "Verdict (max 10 lines) starting \"land 0bc68a8d9946b3413178b4c7562f28679d8aed45\" or \"fix 0bc68a8d9946b3413178b4c7562f28679d8aed45: <findings>\".\n",
    "Verdict ~10 lines starting \"land\" or \"fix\", naming the SHA (\"stale\" if the code differs).\n",
])
def test_no_verdict_and_template_text_stay_missing(tmp_path, monkeypatch, log):
    assert not T.has_verdict(log)
    o = _outcome(tmp_path, monkeypatch, log)
    assert o["success"] == 0 and o["fail_cause"] == "missing_verdict", o


def test_verdict_only_in_committed_report_patch_counts(tmp_path, monkeypatch):
    o = _outcome(tmp_path, monkeypatch, "Reviewed the diff; findings in the report.\n")
    (tmp_path / "out" / "rv-s1.patch").write_text(
        "diff --git a/REVIEW.md b/REVIEW.md\nnew file mode 100644\n--- /dev/null\n+++ b/REVIEW.md\n@@ -0,0 +1,2 @@\n+# Review\n+VERDICT: land\n")
    o = _outcome(tmp_path, monkeypatch, "Reviewed the diff; findings in the report.\n")
    assert o["success"] == 1 and o["fail_cause"] is None, o


def test_a_removed_old_verdict_in_a_patch_does_not_count(tmp_path, monkeypatch):
    log = "Reviewed the diff; findings only.\n"
    _outcome(tmp_path, monkeypatch, log)
    (tmp_path / "out" / "rv-s1.patch").write_text(
        "diff --git a/REVIEW.md b/REVIEW.md\n--- a/REVIEW.md\n+++ b/REVIEW.md\n@@ -1 +1 @@\n-VERDICT: land\n+findings only\n")
    o = _outcome(tmp_path, monkeypatch, log)
    assert o["success"] == 0 and o["fail_cause"] == "missing_verdict", o


def test_a_quoted_older_verdict_in_a_box_log_does_not_count(tmp_path, monkeypatch):
    log = "Reviewed the diff; findings only.\n"
    o = _outcome(tmp_path, monkeypatch, log)
    (tmp_path / "out" / "rv-s1.free.box.log").write_text("cat old-review.md\nVERDICT: land\nLAND 0123456789abcdef\n")
    o = _outcome(tmp_path, monkeypatch, log)
    assert o["success"] == 0 and o["fail_cause"] == "missing_verdict", o
