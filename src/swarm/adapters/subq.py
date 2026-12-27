"""subq: one prompt to a remote reviewer; it gets the diff, not a checkout."""
import re

from swarm.core.tools import Done, Tool

CLOSING = re.compile(r"^subq: \$([\d.]+) \((\d+) in, (\d+) out, ([\d.]+)s\)\s*$", re.M)


class SubQ(Tool):
    checkout = needs_model = builds = False
    any_review = retry_errors = asks = True
    diff_max = "SUBQ_MAX"

    def command(self, job):
        if job.skip(): raise Done("ok", "no-change")
        if (diff := job.diff()) is None:
            if over := job.diff_over(): raise Done("subq_over", str(over))
            raise Done("ok", "no-change")
        return [job.bin, "--timeout", "540", job.framed(f"Independent review of a swarm branch; the diff follows. {job.review_flag}\n\nDIFF:\n{diff}") + job.review_rules]

    def ask(self, job):
        return [job.bin, "--timeout", str(min(540, job.limit)), job.prompt]

    def totals(self, text):
        found = CLOSING.findall(text)
        return (float(found[-1][0]), int(found[-1][1]) or None, int(found[-1][2]) or None, float(found[-1][3])) if found else None
