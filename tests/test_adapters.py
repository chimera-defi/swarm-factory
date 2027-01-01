"""Tool adapters: each tool's command line and environment, and the contract every adapter file keeps."""
import json
import os
import pathlib
import subprocess
import sys

import pytest

from conftest import REPO, git, lane, mkrepo
from swarm.core import needs

BRIEF = "cwd: /x\nlane: any\n\nFix the parser.\n"
JOB = ["nice", "-n", "10", "ionice", "-c3"]
CAPS = {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2", "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2", "MKL_NUM_THREADS": "2", "UV_CONCURRENT_BUILDS": "2",
        "TMPDIR": "TMP", "TEMP": "TMP", "TMP": "TMP"}
OPENCODE_ENV = {**CAPS, "OPENCODE_CONFIG_CONTENT": "SET", "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_LOG_LEVEL": "ERROR", "OPENCODE_PRINT_LOGS": "1"}
LANES = {
    "oc": lane(), "ocpub": lane(privacy="public", variant="low"),
    "codexlane": lane("codex", "m-1", bin="my-codex", service_tier="priority"),
    "claudelane": lane("claude", "small", bin="/usr/bin/claude"),
    "groklane": lane("grok", None),
    "devinlane": lane("devin", "m-big", light_model="m-light", trailer_by_model={"m-big": "Big <a@example.com>", "m-pin": "Pin <a@example.com>"}),
    "subqlane": lane("subq", None), "hamsterlane": lane("hamster", "h-1", sandbox=True)}


def built(stack, name, repo, tid="fix-x", limit=1200, **opts):
    """(command after the systemd scope, environment the command adds) of one job on lane `name`."""
    run, worker = stack.load("run"), stack.load("swarm.core.worker")
    pools = stack.load("swarm.core.pools"); pools.api_key = lambda *a, **k: "test-key"   # never this machine's own key
    task = {"id": tid, "cwd": str(repo), "brief": BRIEF, "opts": opts, "frame_name": "none"}
    spec, early = worker._command(name, task, str(repo), BRIEF, limit)
    if early: return early
    env = {k: v for k, v in spec["env"].items() if os.environ.get(k) != v and k != "XDG_CONFIG_HOME"}
    env = {k: "TMP" if v == task["_job_tmp"] else "SET" if k == "OPENCODE_CONFIG_CONTENT" else v for k, v in env.items()}
    os.rmdir(task["_job_tmp"])
    cmd = [str(a).replace(str(repo), "REPO").replace(str(run.tool("swarm")), "SWARM").replace(sys.executable, "PYTHON") for a in spec["cmd"]]
    return cmd[cmd.index("OOMPolicy=continue") + 1:] if "OOMPolicy=continue" in cmd else cmd, env


@pytest.fixture
def stack(swarm_stack, fake_bin, tmp_path, monkeypatch):
    fake_bin.add_runner_fakes()
    monkeypatch.setattr(needs, "lane_missing", lambda lane: None)   # these tests build commands; no tool has to be installed
    s = swarm_stack(LANES); s.repo = mkrepo(tmp_path / "repo")
    git(s.repo, "checkout", "-q", "-b", "lane/x"); (s.repo / "a.txt").write_text("changed\n"); git(s.repo, "commit", "-qam", "change")
    return s


REVIEW_TAIL = "\n\nYou are an independent reviewer and cannot run tests."
SUBQ_ASK = "Independent review of a swarm branch; the diff follows. \n\nDIFF:\nDIFFTEXT" + REVIEW_TAIL
HAMSTER_ASK = ("Independent review of a swarm branch; the diff follows. You have no checkout, git or test runner: do not look for them, judge from the diff.\n\n"
               + BRIEF + "\n\nDIFF:\nDIFFTEXT" + REVIEW_TAIL)
CODEX = [*JOB, "my-codex", "exec", "-m", "m-1", "-c", "model_reasoning_effort=low", "-c", "service_tier=priority", "--sandbox", "danger-full-access",
         "--skip-git-repo-check", "--", BRIEF]
DEVIN = lambda m: [*JOB, "devin", "--model", m, "--respect-workspace-trust", "false", "--permission-mode", "dangerous", "-p", "--", BRIEF]
OPENCODE = [*JOB, "opencode", "run", "--auto", "--title", "swarm job", "-m", "test/model"]
PUBLIC_ENV = {**OPENCODE_ENV, "OPENCODE_API_KEY": "test-key", "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1"}
DEVIN_ENV = {**CAPS, "DEVIN_DELEGATE_TIMEOUT": "1200"}
COMMANDS = [   # recorded from the code before the adapters existed
    ("oc", "fix-x", {}, [*OPENCODE, "--dir", "REPO", BRIEF], OPENCODE_ENV),
    ("ocpub", "fix-x", {}, [*OPENCODE, "--variant", "low", "--dir", "REPO", BRIEF], PUBLIC_ENV),
    ("codexlane", "fix-x", {}, CODEX, CAPS),
    ("claudelane", "fix-x", {}, [*JOB, "/usr/bin/claude", "-p", "--model", "small", "--dangerously-skip-permissions", BRIEF], CAPS),
    ("groklane", "fix-x", {}, [*JOB, "grok", "-p", BRIEF, "--cwd", "REPO", "--always-approve", "--no-subagents"], CAPS),
    ("devinlane", "fix-x", {}, DEVIN("m-big"), DEVIN_ENV),
    ("devinlane", "rv-x", {}, DEVIN("m-light"), DEVIN_ENV),
    ("devinlane", "fix-x", {"model": "m-pin"}, DEVIN("m-pin"), DEVIN_ENV),
    ("subqlane", "rv-x", {}, ["subq", "--timeout", "540", SUBQ_ASK], CAPS),
    ("hamsterlane", "rv-x", {}, ["PYTHON", "SWARM", "hamster", "--limit", "1140", HAMSTER_ASK], CAPS),
    ("hamsterlane", "fix-x", {}, ["PYTHON", "SWARM", "hamster", "--limit", "1140", "--sandbox", BRIEF], CAPS),
    ("hamsterlane", "fix-x", {"edit": True, "public": False}, ["PYTHON", "SWARM", "hamster", "--limit", "1140", "--edit", BRIEF], CAPS)]


@pytest.mark.parametrize("name,tid,opts,cmd,env", COMMANDS, ids=[f"{c[0]}-{c[1]}-{i}" for i, c in enumerate(COMMANDS)])
def test_the_command_and_environment_of_each_tool(stack, monkeypatch, name, tid, opts, cmd, env):
    run = stack.load("run")
    for key in {*env, "DEVIN_DELEGATE_TIMEOUT"}: monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(run, "subq_diff", lambda *a, **k: "DIFFTEXT"); monkeypatch.setattr(run, "skip_reason", lambda *a, **k: "")
    monkeypatch.setattr(run, "public_brief", lambda cwd, body, o, tid: o.get("public", True))
    monkeypatch.setattr(run.claim, "public_brief", lambda cwd, body, o, tid: o.get("public", True))
    got, extra = built(stack, name, stack.repo, tid, **opts)
    got[-1] = got[-1].split(" List only real defects")[0]
    assert (got, extra) == (cmd, {**env, "SWARM_JOB": tid})


def test_every_adapter_keeps_the_interface(stack, monkeypatch, tmp_path):
    """Also the example of docs/ADAPTERS.md, from a user's folder."""
    app, config, tools = stack.load("swarm.app"), stack.load("swarm.core.config"), stack.load("swarm.core.tools")
    own = tmp_path / "own"; own.mkdir(); page = (REPO / "docs" / "ADAPTERS.md").read_text()
    (own / "aider.py").write_text(page.split("```python\n")[1].split("```")[0]); (own / "broken.py").write_text("import no_such_module\n")
    (own / "grok.py").write_text("from swarm.core.tools import Tool\nclass Mine(Tool):\n    def command(self, job): return ['mine', job.prompt]\n")
    monkeypatch.setattr(config, "_parsed", lambda *a, **k: {"site": {"adapters_dir": str(own)}}); app.wire()
    built_in = {p.stem for p in (REPO / "src/swarm/adapters").glob("*.py")} - {"__init__", "probe"}
    assert set(tools.names()) == built_in | {"aider"} and "no_such_module" in tools.problem({"tool": "broken"})
    known = {n for n in vars(tools.Tool) if not n.startswith("_")}
    for name in tools.names():
        tool = tools.of(name); lane_ = lane(name, "m-1")
        assert not tools.problem(lane_) and {n for n in vars(type(tool)) if not n.startswith("_")} <= known, name
        for key in known: assert callable(getattr(tool, key)) or type(getattr(tool, key)) is type(getattr(tools.Tool, key)) or key == "diff_max", (name, key)
        for review in (False, True):
            job = tools.Job(tool, lane_, "THE PROMPT", id="x", cwd="/x", limit=600, review=review, swarm="swarm", skip=lambda: "", diff=lambda: "DIFFTEXT", diff_over=lambda: 0,
                            no_diff=lambda: False, public=lambda: True, framed=lambda text: "THE PROMPT" + text, review_rules="", review_flag="")
            for cmd in (tool.command(job), tool.ask(job)):
                assert all(isinstance(a, str) and a for a in cmd) and any("THE PROMPT" in a for a in cmd), name
            assert all(isinstance(v, str) for v in job.env.values()), name
        assert (tool.usage(""), tool.totals(""), tool.failure(0, ""), tool.warning(""), tool.plan_out(""), tool.edit_files("", str(tmp_path))) == ({}, None, None, "", False, []), name
        assert isinstance(tool.quota_marker(lane_, "m-1"), str) and isinstance(tool.own_boxes(lane_), str) and isinstance(tool.quota(lane_), (int, float, type(None))), name
    assert tools.of("grok").command(job) == ["mine", "THE PROMPT"], "the user's own file wins"
    log = "Tokens: 12k sent, 3k cache hit, 340 received. Cost: $0.05 message, $0.05 session.\nTokens: 900 sent, 1.5k received. Cost: $0.01 message, $0.06 session.\n"
    assert tools.of("aider").usage(log) == {"tokens_in": 12900, "tokens_out": 1840, "cost_usd": 0.06}


def test_an_adapter_that_only_reviews_gets_no_build_and_needs_no_model(stack, monkeypatch, tmp_path):
    app, config, tools, run = stack.load("swarm.app"), stack.load("swarm.core.config"), stack.load("swarm.core.tools"), stack.load("run")
    own = tmp_path / "own"; own.mkdir()
    for name, checkout in (("reader", True), ("remote", False)):
        (own / f"{name}.py").write_text(f"from swarm.core.tools import Tool\nclass T(Tool):\n    builds = needs_model = False\n    checkout = {checkout}\n    diff_max = 9000\n    def command(self, job): return ['x']\n")
    monkeypatch.setattr(config, "_parsed", lambda *a, **k: {"site": {"adapters_dir": str(own)}}); app.wire()
    monkeypatch.setattr(run, "subq_diff", lambda *a, **k: "DIFFTEXT")
    for name in ("reader", "remote"):
        entry = {k: v for k, v in lane(name, "m").items() if k != "model"}; errors = []
        config._validate_lane(name, entry, errors)
        assert not errors and entry["model"] is None
        monkeypatch.setitem(run.pools.R["lanes"], name, entry)
        mine = lambda tid, rv: run.lane_brief_mine(name, name, tid, stack.repo, "text", {}, rv, 1, 60, False)[0]
        assert mine("rv-x", True) and not mine("fix-x", False), name
