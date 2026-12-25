cwd: /absolute/path/to/project
lane: any
output: reports/slow-tests.md
timeout: 1200
Run python3 -m pytest -q --durations=15 once. Write reports/slow-tests.md with a table of the 15 slowest tests,
the time of each and one line on why it is slow, with file:line. Commit only that file. Do not change any test.
