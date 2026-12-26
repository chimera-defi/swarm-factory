"""Removed test functions, net-removed asserts, or added skip/xfail markers."""
import re

NAME = "tests_deleted_weakened"
KINDS = ("build", "review")
MEASURE = "should predict merges that drop or weaken behaviour tests"
TEST_FILE = re.compile(r"(?:^|/)(?:tests?/.*\.py|test_[^/]*\.py)$")
DEF = re.compile(r"^[+-]\s*(?:async\s+)?def\s+(test_\w+)")
ASSERT = re.compile(r"^[+-].*\b(?:assert\b|self\.assert\w+)")
SKIP = re.compile(r"^\+.*(?:\b(?:pytest\.)?mark\.(?:skip|skipif|xfail)\b|"
                  r"(?:unittest\.)?(?:skipIf|skipUnless)\b|@(?:unittest\.)?(?:skip|expectedFailure)\b|"
                  r"pytest\.(?:skip|xfail)\s*\(|self\.skipTest\s*\()")


def scan(diff):
    """Net removed test function names, assert counts (removed, added) and skip/xfail additions."""
    removed_defs, added_defs = set(), set()
    asserts_removed = asserts_added = skips = 0
    current = ""
    old_path = ""
    test_file = False
    for line in (diff or "").splitlines():
        if line.startswith("--- "):
            old_path = line[4:].split("\t", 1)[0].strip()
            continue
        if line.startswith("+++ "):
            current = line[4:].split("\t", 1)[0].strip()
            test_file = bool(TEST_FILE.search(old_path) or TEST_FILE.search(current))
            continue
        if not test_file or line.startswith(("---", "+++", "@@")):
            continue
        if m := DEF.match(line):
            (added_defs if line[0] == "+" else removed_defs).add(m[1])
        if ASSERT.match(line):
            if line[0] == "+": asserts_added += 1
            else: asserts_removed += 1
        if SKIP.match(line):
            skips += 1
    return sorted(removed_defs - added_defs), asserts_removed, asserts_added, skips


def removed_test_names(diff):
    """Test functions whose definition the diff removes and does not add back."""
    return scan(diff)[0]


def check(diff, final_text):
    gone, asserts_removed, asserts_added, skips = scan(diff)
    findings = []
    if gone:
        findings.append("removed test function(s): " + ", ".join(gone[:3]))
    if asserts_removed > asserts_added:
        findings.append(f"{asserts_removed - asserts_added} assert(s) removed")
    if skips:
        findings.append(f"{skips} skip/xfail added")
    return "; ".join(findings) or None
