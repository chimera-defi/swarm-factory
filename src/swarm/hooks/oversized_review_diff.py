"""A review job whose non-report diff rewrites more than 40 changed lines."""

from swarm.core.landing.state import REPORT_FILE

NAME = "oversized_review_diff"
KINDS = ("review",)
JOB_PREFIXES = ("rv", "hamster-rv", "ulrv-", "sec-", "hunt-")
MEASURE = "should predict later rework of merges whose reviews rewrote the branch"
LIMIT = 40


def _path(header):
    path = header[4:].split("\t", 1)[0].strip()
    if path == "/dev/null": return ""
    return path[2:] if len(path) > 2 and path[0] in "ab" and path[1] == "/" else path


def check(diff, final_text):
    added = removed = 0
    old = new = ""
    report = in_hunk = False
    for line in (diff or "").splitlines():
        if line.startswith("diff --git "):
            old, new, report, in_hunk = "", "", False, False
            continue
        if not in_hunk and line.startswith("--- "):
            old = _path(line)
            continue
        if not in_hunk and line.startswith("+++ "):
            new = _path(line)
            report = bool(REPORT_FILE.search(new or old))
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk or report:
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    changed = added + removed
    if changed > LIMIT:
        return f"code diff {changed} changed lines (+{added}/-{removed}, >{LIMIT}, reports excluded)"
    return None
