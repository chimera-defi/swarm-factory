from swarm.core import gates
from swarm.core.landing.state import JOB_REPORT


def test_read_only_report_is_committed_under_a_name_landing_keeps_off_main():
    line = gates.report_commit_line(("/r", "/r/work/x", "lane/x-swarm", "HEAD"), "audit the repo")
    assert "as REPORT-x.md" in line and "git add -f" in line
    assert JOB_REPORT.search("REPORT-x.md")
