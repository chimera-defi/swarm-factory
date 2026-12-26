"""A byte-identical CLAUDE.md/AGENTS.md pair must load once: the job config drops that CLAUDE.md, never a pair with different text.
Run: python3 -m pytest tests/test_dup_pair_claude.py -q"""
import json
import pathlib

from conftest import REPO  # noqa: F401  (puts src on the path)
from swarm.core import pools
from swarm.core import worker


def env_with_instructions():
    return {"OPENCODE_CONFIG_CONTENT": json.dumps({"instructions": ["CLAUDE.md"], "tool_output": {"max_bytes": 16000}})}


def test_identical_root_pair_loads_once(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "AGENTS.md").write_text("same rules\n"); (repo / "CLAUDE.md").write_text("same rules\n")
    assert pools.claude_entries_without_identical(repo) == []
    env = env_with_instructions()
    worker._job_pair_dedupe(env, {"tree": (repo, repo, "lane/x-swarm", None), "id": "x"}, repo)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"] == []


def test_different_pair_keeps_both_files(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "AGENTS.md").write_text("agents rules\n"); (repo / "CLAUDE.md").write_text("claude rules\n")
    assert pools.claude_entries_without_identical(repo) is None
    env = env_with_instructions()
    worker._job_pair_dedupe(env, {"tree": (repo, repo, "lane/x-swarm", None), "id": "x"}, repo)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"] == ["CLAUDE.md"]


def test_claude_without_agents_keeps_entry(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "CLAUDE.md").write_text("standalone\n")
    assert pools.claude_entries_without_identical(repo) is None
    env = env_with_instructions()
    worker._job_pair_dedupe(env, {"tree": (repo, repo, "lane/x-swarm", None), "id": "x"}, repo)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"] == ["CLAUDE.md"]


def test_nested_identical_pair_skips_only_that_dir(tmp_path):
    repo = tmp_path / "repo"; sub = repo / "pkg" / "web"; sub.mkdir(parents=True)
    (repo / "AGENTS.md").write_text("root rules\n"); (repo / "CLAUDE.md").write_text("root rules\n")
    (sub / "AGENTS.md").write_text("web rules\n"); (sub / "CLAUDE.md").write_text("web other\n")
    entries = pools.claude_entries_without_identical(repo, sub)
    assert entries == [str(sub / "CLAUDE.md")]
    env = env_with_instructions()
    worker._job_pair_dedupe(env, {"tree": (repo, repo, "lane/x-swarm", None), "id": "x"}, sub)
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["instructions"] == [str(sub / "CLAUDE.md")]


def test_identical_pair_below_cwd_is_not_the_jobs_pair(tmp_path):
    repo = tmp_path / "repo"; (repo / "sub").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("a\n"); (repo / "CLAUDE.md").write_text("b\n")
    (repo / "sub" / "AGENTS.md").write_text("s\n"); (repo / "sub" / "CLAUDE.md").write_text("s\n")
    assert pools.claude_entries_without_identical(repo, repo) is None


def test_pair_drop_all_only_when_every_claude_is_identical(tmp_path):
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "AGENTS.md").write_text("same\n"); (repo / "CLAUDE.md").write_text("same\n")
    assert pools.pair_drop_all(repo) is True
    (repo / "CLAUDE.md").write_text("other\n")
    assert pools.pair_drop_all(repo) is False
    (repo / "CLAUDE.md").unlink()
    assert pools.pair_drop_all(repo) is False
