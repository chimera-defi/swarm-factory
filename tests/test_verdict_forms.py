# merged from test_verdict_forms_916.py
"""verdicts written as LAND / Verdict: **LAND** / land <sha> / PASS <sha> / MERGE OK or only in out/<job>.patch count as given; findings, templates and a quoted older verdict in a .box.log stay missing."""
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

# merged from test_landing_verdict_forms_1229.py
"""Review verdict forms telemetry counts as given must be readable by the lander's parser too."""
import pytest as _landingverdictforms1_pytest

from swarm.core import telemetry as _landingverdictforms1_T
from swarm.core.landing import ready


_landingverdictforms1_FORMS = [
    ("LAND — review committed at `3b5bbfbc555a8c2415b82a5aaa50b36c373729f1` in `review-f4ebc3e.md`.\n", "land"),
    ("Reviewed at 537caec. Verdict: **LAND** — no shipping bugs found.\n", "land"),
    ("Report committed: `dd9eb792fba25e52926810372f1a6a28c0ad78e7`. VERDICT: land\n", "land"),
    ("land 0bc68a8d9946b3413178b4c7562f28679d8aed45\n", "land"),
    ("fix d72f8717c8: repo paths claimed `~` support but did not expand it; stale REQUIREMENTS duplicates\n", "drop"),
    ("PASS 85fd5c3b91567bf35917b8bad55acf51ef0e5e05\n", "land"),
    ("MERGE OK, reviewed SHA `1fc56cc51d51775300dc9a0aa8dc782551af1b99`.\n", "land"),
]


@_landingverdictforms1_pytest.mark.parametrize("log,want", _landingverdictforms1_FORMS)
def test_lander_reads_the_verdict_forms_telemetry_accepts(log, want):
    assert _landingverdictforms1_T.has_verdict(log)
    assert ready.parse_verdict(log) == want
    assert ready.review_outcome(log)[0] == want


@_landingverdictforms1_pytest.mark.parametrize("log", [
    "VERDICT: land | fix | drop\n",
    "Verdict: land | drop\n",
    "x = 'verdict: land'\n",
    "land only if tests pass\n",
    "fix later after review\n",
    "Two findings, no recommendation.\n",
])
def test_templates_code_and_conditional_land_stay_unreadable(log):
    assert ready.parse_verdict(log) is None


NEGATED = [
    "LAND — do not land\n",
    "LAND — do not land, reason\n",
    "Reviewed at 537caec. Verdict: **LAND** — do not land.\n",
    "LAND — cannot land\n",
    "land 0bc68a8d9946b3413178b4c7562f28679d8aed45: cannot land\n",
    "Report committed: `dd9eb792fba25e52926810372f1a6a28c0ad78e7`. VERDICT: do not land\n",
    "PASS 85fd5c3b91567bf35917b8bad55acf51ef0e5e05 — do not land\n",
    "MERGE OK — do not merge\n",
]
CONDITIONAL = [
    "LAND — only after the fixes below\n",
    "Verdict: **LAND** — land once tests pass\n",
    "LAND — land once fixed\n",
    "Reviewed at 537caec. Verdict: **LAND** — land once the flaky test passes.\n",
]


@_landingverdictforms1_pytest.mark.parametrize("log", NEGATED + CONDITIONAL)
def test_a_negated_or_conditional_review_never_reads_as_land(log):
    from swarm.core.landing import review as landing_review
    assert ready.parse_verdict(log) == "drop"          # never auto-land
    assert landing_review.review_outcome(log)[0] in ("fix", "drop")
    assert ready.review_outcome(log)[0] == "drop"


@_landingverdictforms1_pytest.mark.parametrize("log", [
    "VERDICT: land — both fixes reproduce as real misses on base c65b9afd64, whole touched file passes on HEAD, "
    "old-vs-new grids move answers only missed→caught with no caught→ignored regression, merge clean; commands: `pytest -q`.\n",
    "VERDICT: land, report-only audit diff with no code change and no visible defect; nothing runnable from the diff, tests untested here.\n",
    "VERDICT: land — report is accurate after the gzip-number fix; verified with `node measure.mjs`.\n",
    "VERDICT: land. The change is data and docs only, the touched tests pass, and main is an ancestor, so the merge reverts nothing.\n",
    "VERDICT: land -- requested changes present and Python-verified; no defect proven.\n",
])
def test_incidental_only_after_before_words_do_not_turn_a_land_into_a_fix(log):
    assert ready.parse_verdict(log) == "land"
    assert ready.review_outcome(log)[0] == "land"
    assert ready.wants_fix(log) is False


def test_review_fixes_does_not_queue_a_fix_for_prose_only_land(tmp_path):
    import types
    from swarm.addons import operator
    out = tmp_path / "out"
    out.mkdir()
    log = out / "rv-demo.prime.log"
    log.write_text("VERDICT: land — old-vs-new grids move answers only missed→caught with no caught→ignored regression, merge clean; commands run.\n")
    queued = []
    env = types.SimpleNamespace(
        ROOT=tmp_path, FIX_DAYS=7, FIX_PER_RUN=6,
        land_ready=types.SimpleNamespace(dropped_branches=lambda root: set(), wants_fix=ready.wants_fix, review_outcome=ready.review_outcome),
        add_brief=lambda *a: queued.append(a) or True,
    )
    assert operator.review_fixes({}, now=log.stat().st_mtime + 1, env=env) == ""
    assert queued == []
