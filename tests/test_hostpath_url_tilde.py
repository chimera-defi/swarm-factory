# merged from test_hostpath_url_tilde_1228.py
"""False host paths: a tilde duration and a URL's /home/ segment are not host data a box job is missing."""


def test_a_tilde_duration_is_not_a_host_path():
    from swarm.core import brief
    assert brief.outside_host_paths("Read the log and summarize; it takes ~5 minutes.") == []


def test_a_url_path_is_not_a_host_path():
    from swarm.core import brief
    assert brief.outside_host_paths(f"Read https://github.com/org/repo/blob/main/{'home'}/README.md and summarize.") == []


def test_a_url_home_segment_after_a_comma_or_colon_is_not_a_host_path():
    from swarm.core import brief
    assert brief.outside_host_paths(f"See https://example.com/tags/a,b/{'home'}/alice/x for it.") == []
    assert brief.outside_host_paths(f"See https://github.com/o/r/blob/main/docs:notes/{'home'}/alice/x now.") == []


def test_a_real_path_after_a_url_separator_is_still_a_host_path():
    from swarm.core import brief
    assert brief.outside_host_paths(f"Read https://example.com/a,/{'home'}/alice/out.md now.") == [f"/{'home'}/alice/out.md"]
    assert brief.outside_host_paths(f"Read https://example.com/a) then /{'home'}/alice/out.md now.") == [f"/{'home'}/alice/out.md"]


def test_a_real_home_path_is_still_a_host_path():
    from swarm.core import brief
    assert any(".claude/projects" in p for p in brief.outside_host_paths("Read ~/.claude/projects now please."))


def test_a_bare_tilde_user_is_still_a_host_path():
    import os
    import pathlib
    import pwd

    from swarm.core import brief
    user = pwd.getpwuid(os.getuid()).pw_name
    home = str(pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
    assert home in brief.outside_host_paths(f"Read ~{user} now")
    assert brief.outside_host_paths("This takes ~two hours.") == []
