"""Report-vs-build helper for the landed-rate scorer (typerank_784.py).

A report brief is one whose ending is an answer, not a merge: config.report_only() on its text,
or a mid-line "Read only:" (config.report_only matches only at line start).
The `run:` line is stripped first, because sandbox and render builds carry one and are builds.
"""
import pathlib, re, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from swarm.core.config import report_only

BRIEF_DIRS = ("done", "queue", "taken", "queue-merged", "queue-parked")


def brief_text(root, job):
    for d in BRIEF_DIRS:
        p = pathlib.Path(root) / d / (job + ".md")
        if p.is_file():
            return p.read_text(errors="ignore")
    return ""


def is_report(root, job):
    if job.startswith(("land-", "res-", "resb-", "rb-", "rbb-")):
        return False
    if job.startswith("read-"):
        return True
    text = brief_text(root, job)
    body = re.sub(r"(?m)^run:.*$", "", text)
    return report_only(job, body) or bool(re.search(r"(?i)\bread only\s*[:,;]", body))


def report_used(root, job, status, det):
    ok_status = bool(re.fullmatch(r"ok(?::.*)?", status or ""))
    if not ok_status and "applied live" not in det:
        return False
    if "applied live" in det:
        return True
    text = brief_text(root, job)
    m = re.search(r"(?m)^output:[ \t]*(\S+)", text)
    if not m:
        m = re.search(r"(?i)\bwrite\b[^\n]*?\bto\s+`?([^\s`]+)", text)
    out = pathlib.Path(m.group(1)).expanduser() if m else None
    if out and not out.is_absolute():
        c = re.search(r"(?m)^cwd:[ \t]*(\S+)", text)
        if c:
            out = pathlib.Path(c.group(1)) / out
    if out and out.is_file() and out.stat().st_size > 0:
        return True
    return job.startswith("read-") and ok_status and bool(re.search(r"commits=[1-9]|applied live", det or ""))
