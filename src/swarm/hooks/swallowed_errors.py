"""Added bare/broad except with pass, or an except list widened to Exception."""
import re

NAME = "swallowed_errors"
KINDS = ("build", "review")
MEASURE = "should predict merges that hide failing error paths"
EXCEPT = re.compile(r"^(\s*)except(?:\s+([^:]+?))?\s*:(.*)$")


def _broad(clause):
    c = (clause or "").strip()
    return not c or bool(re.search(r"\b(?:Base)?Exception\b", c))


def _flush(hunk, findings):
    for i, line in enumerate(hunk):
        if not line.startswith("+"):
            continue
        m = EXCEPT.match(line[1:])
        if not m or not _broad(m[2]):
            continue
        ind = m[1]
        nxt = hunk[i + 1][1:] if i + 1 < len(hunk) and hunk[i + 1][:1] in ("+", " ") else ""
        if (m[3] or "").strip() == "pass" or nxt.strip() == "pass":
            findings.append(f"broad except with pass at indent {len(ind)}")
        for r in hunk:
            if not r.startswith("-"):
                continue
            rm = EXCEPT.match(r[1:])
            if rm and rm[1] == ind and not _broad(rm[2]):
                findings.append("except list widened to Exception")
                break


def check(diff, final_text):
    findings, hunk = [], []
    for line in (diff or "").splitlines():
        if line.startswith("@@") or line.startswith("diff --git"):
            _flush(hunk, findings); hunk = []
        elif line and not line.startswith(("+++", "---")):
            hunk.append(line)
    _flush(hunk, findings)
    return "; ".join(dict.fromkeys(findings)) or None
