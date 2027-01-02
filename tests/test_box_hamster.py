"""Hamster client and sandbox tests with a fake service."""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import hamster


def test_a_patch_on_the_flat_module_reaches_the_moved_client(monkeypatch):
    from swarm.boxes import hamster as flat
    seen = []

    def call(tool, args, *a):
        seen.append(tool)
        return {"status": "working", "invocationId": "i1"}

    monkeypatch.setattr(flat, "call", call)
    monkeypatch.setattr(flat.time, "sleep", lambda _s: None)
    assert flat.ask(flat.call, "b", limit=0)[0] == 124
    assert seen == ["create", "update"]


def test_a_stalled_remote_is_given_up_early(monkeypatch):
    from swarm.boxes import hamster as flat
    seen = []

    def call(tool, args, *a):
        seen.append(tool)
        if tool == "create":
            return {"status": "working", "invocationId": "i1", "progress": {"stalled": "instance cold"}}
        return {"status": "working", "invocationId": "i1", "progress": {"stalled": "instance cold"}}

    monkeypatch.setattr(flat, "call", call)
    monkeypatch.setattr(flat.time, "sleep", lambda _s: None)
    monkeypatch.setattr(flat, "COLD_S", 0)
    rc, text = flat.ask(flat.call, "b", limit=30)
    assert rc == 124 and seen[-1] == "update" and "ended working" in text
    assert seen.count("read") == 1   # one stalled read gives up; polling to the limit reads forever


def test_no_login_file_is_said_plainly(tmp_path, monkeypatch):
    monkeypatch.setattr(hamster, "SEC", tmp_path)
    with pytest.raises(SystemExit) as e: hamster.balance(hamster.call)
    assert str(tmp_path / "token.json") in str(e.value) and "login" in str(e.value)


def test_an_answer_that_edits_outside_the_named_files_or_breaks_syntax_changes_nothing(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    for name in ("a.py", "other.py"):
        (repo / name).write_text("x = 1\n")
    block = "@@FILE {}\n@@FIND\nx = 1\n@@WITH\n{}\n@@END\n"
    good = block.format("a.py", "x = 2")
    for bad in (block.format("other.py", "x = 2"), block.format("a.py", "x = (")):
        assert hamster.apply(good + bad + "DONE\n", str(repo), ["a.py"], "s")[0] == 1
        assert (repo / "a.py").read_text() == "x = 1\n" and (repo / "other.py").read_text() == "x = 1\n"


def _hamster_cmd(swarm_stack, tmp_path, monkeypatch, name, sandbox, tid, body, privacy="safe", repos=None, opts=None):
    from conftest import lane, mkrepo
    repo = mkrepo(tmp_path / name)
    st = swarm_stack(
        {"hamster": lane(tool="hamster", model="h/m", gateway="h", privacy=privacy, cap=2, sandbox=sandbox)},
        repos={"public": [str(repo)]} if repos is None else repos,
    )
    st.load("run")
    from swarm.core import clean, worker
    (tmp_path / "t").mkdir(exist_ok=True)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:   # a short path under tmp_path (no entry outside it, no host /tmp)
        monkeypatch.setattr(clean, "TMP", f"/proc/self/fd/{fd}/t")
        task = {"id": tid, "cwd": str(repo), "brief": body, "opts": dict(opts or {})}
        spec, err = worker._command("hamster", task, str(repo), body, 1200)
        assert err is None
        td = pathlib.Path(spec["env"]["TMPDIR"])
        rp = str(td.resolve())
        assert td.is_dir() and len(str(td)) <= 40 and td.name.startswith("swarm-j-")
    finally:
        os.close(fd)
    assert not rp.startswith(str(pathlib.Path(worker.ROOT).resolve()) + os.sep)
    assert subprocess.run(["git", "-C", str(td), "rev-parse", "--show-toplevel"], capture_output=True).returncode != 0
    return spec["cmd"], repo


def test_hamster_build_uses_sandbox_only_when_the_flag_is_on_and_the_repo_is_public(swarm_stack, tmp_path, monkeypatch):
    body = "Edit a.txt to say done.\n"
    off, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "off", False, "fix-off", body)
    assert "--sandbox" not in off and "--edit" not in off
    on, repo = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "on", True, "fix-on", body, opts={"edit": True})
    assert "--sandbox" in on and "--edit" not in on
    rv, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "rv", True, "rv-on", "Independent review.\n")
    assert "--sandbox" not in rv and "--edit" not in rv
    feed, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "feed", True, "hamster-rv-repo-abcdef12", "Review this small landed commit.\n")
    assert "--sandbox" not in feed and "--edit" not in feed
    plan, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "plan", True, "plan-x", "Outline a plan for testing.\n")
    assert "--sandbox" not in plan and "--edit" not in plan
    ask, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "ask", True, "ask-x", "How does this work?\n")
    assert "--sandbox" not in ask and "--edit" not in ask
    build, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "build", True, "fix-x", body)
    assert "--sandbox" in build
    private_repo, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "privrepo", True, "fix-priv-repo", body, repos={"private": [str(tmp_path / "privrepo")]})
    assert "--sandbox" not in private_repo
    private_marker, _ = _hamster_cmd(swarm_stack, tmp_path, monkeypatch, "privbody", True, "fix-priv-body", "Write to someone@example.com.\n")
    assert "--sandbox" not in private_marker


def test_the_one_file_box_runtime_reads_box_routing_and_commits_an_edit(tmp_path, monkeypatch, capsys):
    from conftest import mkrepo
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({
        "lanes": {"hamster": {"tool": "hamster", "model": "box/model", "floor_usd": 0.25}},
        "site": {"hamster_secrets": "~/secrets/hamster", "hamster_instance": "instance-id", "hamster_org": "org-id"},
        "repos": {"unowned": []},
    }))
    monkeypatch.setenv("SWARM_ROUTING", str(routing))
    spec = importlib.util.spec_from_file_location("hamster_box_runtime_test", ROOT / "src/swarm/boxes/hamster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SEC == pathlib.Path.home() / "secrets/hamster"
    assert mod.INSTANCE == "instance-id" and mod.ORG == "org-id"

    repo = mkrepo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    brief = "Edit a.txt to say done."
    answer = "@@FILE a.txt\n@@FIND\nbase\n@@WITH\ndone\n@@END\nDONE\n"
    prompts = []
    def call(tool, args, *rest):
        if tool == "create": prompts.append(args["body"])
        return {"invocationId": "i1", "status": "completed", "result": {"text": answer, "usage": {"toolCalls": 0}}}
    monkeypatch.setattr(mod, "balance", lambda call: 2.0)
    monkeypatch.setattr(mod, "call", call)
    assert mod.main(["--limit", "120", "--edit", brief]) == 0
    assert "===== a.txt =====" in prompts[0] and "base" in prompts[0]
    assert (repo / "a.txt").read_text() == "done\n"
    assert subprocess.run(["git", "-C", str(repo), "diff", "--quiet"], capture_output=True).returncode == 0
    out = capsys.readouterr().out
    assert "hamster: committed a.txt" in out
    assert "hamster: wall=" in out and "spent=$0.0000 balance=$2.0000 model=box/model" in out


def test_the_box_runtime_runs_as_one_file_and_reports_a_missing_login(tmp_path):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {"hamster": {"tool": "hamster", "model": "box/model"}}, "site": {"hamster_secrets": "~/secrets/hamster"}}))
    env = {"HOME": str(tmp_path / "home"), "SWARM_ROUTING": str(routing), "PATH": os.environ.get("PATH", "")}
    r = subprocess.run([sys.executable, str(ROOT / "src/swarm/boxes/hamster.py"), "--limit", "1", "fix it"], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode != 0
    assert "no login file" in r.stderr and "secrets/hamster/token.json" in r.stderr


def test_main_prints_the_token_estimate_and_measured_reply_tokens(capsys, monkeypatch):
    monkeypatch.setattr(hamster, "balance", lambda call: 2.0)
    monkeypatch.setattr(hamster, "call", lambda *args: {"status": "completed", "result": {"text": "done", "usage": {"toolCalls": 0}}})
    assert hamster.main(["fix it"]) == 0
    out = capsys.readouterr().out
    assert "tokens~est=" in out and "tool_calls=0" in out
    monkeypatch.setattr(hamster, "call", lambda *args: {"status": "completed", "result": {"text": "done", "usage": {"toolCalls": 1, "input_tokens": 5, "output_tokens": 7}}})
    assert hamster.main(["fix it"]) == 0
    out = capsys.readouterr().out
    assert "tokens=in=5 out=7" in out and "tool_calls=1" in out and "tokens~est" not in out
    monkeypatch.setattr(hamster, "call", lambda *args: {"status": "completed", "result": {"text": "done", "metrics": {"usage": {"toolCalls": [1, 2, 3], "input_tokens": 5}}}})
    assert hamster.main(["fix it"]) == 0
    out = capsys.readouterr().out
    assert "tool_calls=3" in out and "tokens=in=5" in out
