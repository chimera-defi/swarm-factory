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
