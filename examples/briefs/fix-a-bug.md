cwd: /absolute/path/to/project
lane: any
check: python3 -m pytest -q tests/test_dates.py
parse_date("2026-02-30") in dates.py returns None instead of raising ValueError.
First add a test in tests/test_dates.py that fails for this reason. Then fix parse_date.
Change nothing else. Report the cause in one sentence, and the commit.
