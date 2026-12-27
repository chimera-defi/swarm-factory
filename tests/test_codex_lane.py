"""Codex lane: `codex exec` through my-codex, and its usage-limit and 429 errors pause it."""
import pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
from swarm.app import tools
from swarm.core import causes, worker


def test_argv_passes_model_effort_and_tier():
    codex = tools.of("codex")
    cmd = codex.command(tools.Job(codex, {"model": "gpt-6.3-astra", "bin": "my-codex", "service_tier": "priority"}, "-do it"))
    assert cmd[:4] == ["my-codex", "exec", "-m", "gpt-6.3-astra"]
    assert "model_reasoning_effort=medium" in cmd and "service_tier=priority" in cmd
    assert cmd[-2:] == ["--", "-do it"]


def test_usage_limit_and_429_read_as_quota():
    for line in ("ERROR: You've hit your usage limit. Try again in 3 days 2 hours.",
                 "ERROR: exceeded retry limit, last status: 429 Too Many Requests"):
        assert worker.QUOTA.search(worker.final_process_error("working\n" + line + "\n")), line
    assert causes.QUOTA.search("You've hit your usage limit.")


def test_quota_words_in_the_echoed_brief_are_not_an_error():
    assert worker.final_process_error("user\nfix the usage limit reached message\ncodex\ndone\n") == ""


def test_an_error_line_in_the_echoed_brief_is_not_the_final_error():
    assert worker.final_process_error("user\nERROR: You've hit your usage limit\ncodex\ndone\n") == ""


def test_codex_prefixed_line_is_a_final_error():
    assert worker.QUOTA.search(worker.final_process_error("working\ncodex: You've hit your usage limit\n"))
