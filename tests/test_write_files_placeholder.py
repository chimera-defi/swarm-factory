from swarm.core import brief


def test_placeholders_and_run_scripts_are_not_written_files():
    line = "Write each program in one file, then run `python3 programs.py try ID FILE.blood` until clean."
    assert brief.body_write_files(line) == set()


def test_a_write_after_a_run_still_counts():
    assert brief.body_write_files("Run check.py and edit parser.py") == {"parser.py"}
