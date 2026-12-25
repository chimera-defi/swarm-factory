"""A build whose final answer claims done with no diff."""
import re

NAME = "empty_done"
KINDS = ("build",)
MEASURE = "should reduce builds that report done without landing a change"
DONE = re.compile(r"(?i)\b(?:all\s+)?(?:done|completed?|finished|fixed|implemented|resolved|success(?:ful(?:ly)?)?)\b")
NOT_DONE = re.compile(r"(?i)\b(?:not\s+(?:done|fixed|completed|implemented|finished)|could\s*not|couldn't|unable\s+to|blocked)\b")


def check(diff, final_text):
    if (diff or "").strip():
        return None
    tail = "\n".join((final_text or "").splitlines()[-20:])
    if DONE.search(tail) and not NOT_DONE.search(tail):
        return "claims done with no diff"
    return None
