cwd: /absolute/path/to/project
lane: any
check: python3 -m pytest -q tests/test_slugify.py
Add slugify(text) to text_utils.py: lower case, words joined by "-", no leading or trailing "-".
Add tests/test_slugify.py with three cases. Report the commit.
