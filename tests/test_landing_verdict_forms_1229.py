"""Review verdict forms telemetry counts as given must be readable by the lander's parser too."""
import pytest

from swarm.core import telemetry as T
from swarm.core.landing import ready


FORMS = [
    ("LAND — review committed at `3b5bbfbc555a8c2415b82a5aaa50b36c373729f1` in `review-f4ebc3e.md`.\n", "land"),
    ("Reviewed at 537caec. Verdict: **LAND** — no shipping bugs found.\n", "land"),
    ("Report committed: `dd9eb792fba25e52926810372f1a6a28c0ad78e7`. VERDICT: land\n", "land"),
    ("land 0bc68a8d9946b3413178b4c7562f28679d8aed45\n", "land"),
    ("fix d72f8717c8: repo paths claimed `~` support but did not expand it; stale REQUIREMENTS duplicates\n", "drop"),
    ("PASS 85fd5c3b91567bf35917b8bad55acf51ef0e5e05\n", "land"),
    ("MERGE OK, reviewed SHA `1fc56cc51d51775300dc9a0aa8dc782551af1b99`.\n", "land"),
]


@pytest.mark.parametrize("log,want", FORMS)
def test_lander_reads_the_verdict_forms_telemetry_accepts(log, want):
    assert T.has_verdict(log)
    assert ready.parse_verdict(log) == want
    assert ready.review_outcome(log)[0] == want


@pytest.mark.parametrize("log", [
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


@pytest.mark.parametrize("log", NEGATED + CONDITIONAL)
def test_a_negated_or_conditional_review_never_reads_as_land(log):
    from swarm.core.landing import review as landing_review
    assert ready.parse_verdict(log) == "drop"          # never auto-land
    assert landing_review.review_outcome(log)[0] in ("fix", "drop")
    assert ready.review_outcome(log)[0] == "drop"


@pytest.mark.parametrize("log", [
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
