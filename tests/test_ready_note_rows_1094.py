from swarm.core.landing import ready


def test_a_note_row_does_not_replace_the_job_outcome(tmp_path):
    (tmp_path / "STATUS.tsv").write_text(
        "12:29Z\tcommandcode\tj-1\tok\tcommits=1\t2026-12-28T12:29Z\n"
        "12:29Z\t-\tj-1\ttask row skipped\tOperationalError: database is locked\t2026-12-28T12:29Z\n")
    assert ready._job_states(tmp_path)["j-1"] == "ok"
