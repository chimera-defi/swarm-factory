"""Removed test functions, net-removed asserts, or added skip/xfail markers."""
import re

NAME = "tests_deleted_weakened"
KINDS = ("build", "review")
MEASURE = "should predict merges that drop or weaken behaviour tests"
TEST_FILE = re.compile(r"(?:^|/)(?:tests?/.*\.py|test_[^/]*\.py)$")
DEF = re.compile(r"^[+-]\s*(?:async\s+)?def\s+(test_\w+)")
ASSERT = re.compile(r"^[+-].*\b(?:assert\b|self\.assert\w+)")
SKIP = re.compile(r"^\+.*(?:@[\w.]*(?:mark\.(?:skip|skipif|xfail))|@(?:unittest\.)?(?:skip|skipIf|skipUnless|expectedFailure)\b|"
                  r"pytest\.(?:skip|xfail)\s*\(|self\.skipTest\s*\()")


def check(diff, final_text):
    removed_defs, added_defs, findings = set(), set(), []
    asserts_removed = asserts_added = 0
    skips = 0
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
    gone = sorted(removed_defs - added_defs)
    if gone:
        findings.append("removed test function(s): " + ", ".join(gone[:3]))
    if asserts_removed > asserts_added:
        findings.append(f"{asserts_removed - asserts_added} assert(s) removed")
    if skips:
        findings.append(f"{skips} skip/xfail added")
    return "; ".join(findings) or None
