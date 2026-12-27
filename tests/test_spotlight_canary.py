"""Spotlight canary: off by default, host jobs by repo/type/share with the arm recorded, and the OpenCode 1.x plugin's safe() rules."""
import hashlib
import json
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from conftest import lane
from swarm.boxes import agent37
from swarm.core import execute, pools, worker
from swarm.core import config as _config

EXP = {"full_codemode": True, "codemode_repl": True, "codemode_shell_timeout": True}


def _wire(monkeypatch, btype="build"):
    monkeypatch.setattr(execute, "_run", SimpleNamespace(sandbox_a37=agent37))
    monkeypatch.setattr(worker, "_run", SimpleNamespace(
        ROOT=pathlib.Path("/tmp/swarm-spotlight-test"), telemetry=SimpleNamespace(brief_type=lambda j, t: btype)))


def _arm(L, tid, repo, jtype=None, box=False):
    return pools.spotlight_arm(L, tid, repo, jtype, box=box)


def test_off_by_default_changes_nothing(monkeypatch):
    _wire(monkeypatch)
    base = {"model": "m/flex", "options": {"reasoningEffort": "low"}, "tool": "opencode"}
    off = {**base, "spotlight": {"share": 0.0, "repos": ["w"], "types": ["build"]}}
    a = worker._opencode_attempt(off, None, {}, {"id": "job-1", "opts": {}}, "/w", "brief")
    b = worker._opencode_attempt(base, None, {}, {"id": "job-1", "opts": {}}, "/w", "brief")
    assert a == b
    env = a[3]
    assert not [k for k in env if k.startswith("SPOTLIGHT")]
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]).get("plugin") is None
    task = {"id": "job-1", "opts": {}}
    worker._opencode_attempt(off, None, {}, task, "/w", "brief")
    assert task["spotlight"] == 0 and task["codemode"] == 0


def test_arm_choice_and_fail_closed():
    L = lane(spotlight={"share": 1.0, "repos": ["repox"], "types": ["build"]})
    assert _arm(L, "job-1", "repox", "build") is True
    assert _arm(L, "job-1", "other", "build") is None          # unknown repo: fail closed
    assert _arm(L, "job-1", "repox", "scan") is None           # type outside the list
    assert _arm(L, "job-1", "repox", None) is None             # unknown type with types set
    assert _arm(L, "job-1", "repox", "build", box=True) is None
    anyt = lane(spotlight={"share": 1.0, "repos": ["repox"]})
    assert _arm(anyt, "job-1", "repox", "scan") is True        # absent types = all types
    assert _arm(anyt, "job-1", "repox", None) is True
    zero = lane(spotlight={"share": 0.0, "repos": ["repox"]})
    assert _arm(zero, "job-1", "repox", "build") is None
    empty = lane(spotlight={"share": 1.0, "repos": []})
    assert _arm(empty, "job-1", "repox", "build") is None
    bad = lane(spotlight={"share": "high", "repos": ["repox"]})
    assert _arm(bad, "job-1", "repox", "build") is None
    norepos = lane(spotlight={"share": 1.0})
    assert _arm(norepos, "job-1", "repox", "build") is None


def test_arm_hash_is_the_spotlight_salt():
    L = lane(spotlight={"share": 0.5, "repos": ["repox"]})
    ids = [f"job-{i}" for i in range(200)]
    picked = {i for i in ids if _arm(L, i, "repox", "build")}
    expect = {i for i in ids if int(hashlib.md5((i + ":spotlight").encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < 0.5}
    assert picked == expect and 60 <= len(picked) <= 140
    cm = {i for i in ids if pools.codemode_arm(lane(codemode={"share": 0.5, "bin": "/x"}), i, jtype="build")}
    assert cm == {i for i in ids if int(hashlib.md5((i + ":codemode").encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < 0.5}


def test_codemode_types_filter():
    L = lane(codemode={"share": 1.0, "bin": "/opt/oc2/opencode", "types": ["build", "review"]})
    assert pools.codemode_arm(L, "job-1", jtype="build")
    assert pools.codemode_arm(L, "job-1", jtype="review")
    assert pools.codemode_arm(L, "job-1", jtype="scan") is None
    assert pools.codemode_arm(L, "job-1", jtype=None) is None
    allt = lane(codemode={"share": 1.0, "bin": "/opt/oc2/opencode"})
    assert pools.codemode_arm(allt, "job-1", jtype="scan")
    assert pools.codemode_arm(allt, "job-1", jtype=None)
    none_t = lane(codemode={"share": 1.0, "bin": "/opt/oc2/opencode", "types": []})
    assert pools.codemode_arm(none_t, "job-1", jtype="build") is None


def test_config_validation():
    base = {"lanes": {"fw": lane()}, "kinds": {}, "repos": {"workspace": "", "public": [], "safe": [], "private": [], "shared_dirs": []}, "quota": {}, "schedule": {"total": 1}}
    def errs(extra):
        cfg = json.loads(json.dumps(base)); cfg["lanes"]["fw"].update(extra)
        return [e for e in _config.validate(cfg) if "spotlight" in e or "codemode" in e]
    assert errs({"codemode": {"share": 0.5, "bin": "/x", "types": ["build", "nope"]}}) == ["lane fw codemode.types must list build|review|scan|plan"]
    assert errs({"codemode": {"share": 0.5, "bin": "/x", "types": "build"}}) == ["lane fw codemode.types must list build|review|scan|plan"]
    assert errs({"codemode": {"share": 0.5, "bin": "/x", "zz": 1}}) == ["lane fw codemode keys"]
    assert errs({"codemode": {"share": 0.5, "bin": "/x", "types": ["build"]}}) == []
    assert errs({"spotlight": {"share": 0.5, "repos": ["a"], "types": ["x"]}}) == ["lane fw spotlight.types must list build|review|scan|plan"]
    assert errs({"spotlight": {"share": 1.5, "repos": ["a"]}}) == ["lane fw spotlight.share must be a number 0..1"]
    assert errs({"spotlight": {"share": 0.5, "repos": "a"}}) == ["lane fw spotlight.repos must be name strings"]
    assert errs({"spotlight": {"share": 0.5}}) == ["lane fw spotlight.repos must be name strings"]
    assert errs({"spotlight": {"share": 0.5, "repos": ["a"], "zz": 1}}) == ["lane fw spotlight keys"]
    assert errs({"spotlight": {"share": 0.5, "repos": ["a"], "types": ["build"]}}) == []


def test_armed_job_loads_the_plugin_for_that_job_only(monkeypatch, configure):
    configure({"spotlight.url": "https://rank.example/v1", "spotlight.key": ""})
    _wire(monkeypatch, btype="build")
    swarm_dir = pathlib.Path("/tmp/swarm-spotlight-test")
    L = lane(spotlight={"share": 1.0, "repos": ["repox"], "types": ["build"]})
    task = {"id": "job-1", "opts": {}}
    model, variant, cmd, env = worker._opencode_attempt(L, None, {}, task, "/tmp/x/repox", "do it")
    assert task["spotlight"] == 1 and task["codemode"] == 0
    assert env["SPOTLIGHT_ROOT"] == "/tmp/x/repox"
    assert env["SPOTLIGHT_LOG"] == str(swarm_dir / "spotlight.jsonl")
    assert env["SPOTLIGHT_STOP"] == str(swarm_dir / "spotlight.STOP")
    assert env["SPOTLIGHT_URL"] == "https://rank.example/v1" and "SPOTLIGHT_ALL" not in env and "SPOTLIGHT_KEY_FILE" not in env
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["plugin"] == [str(pools.SPOTLIGHT_PLUGIN)]
    assert pools.SPOTLIGHT_PLUGIN.exists()
    assert cmd == worker._opencode_attempt({"tool": "opencode", "model": L["model"]}, None, {}, {"id": "job-1", "opts": {}}, "/tmp/x/repox", "do it")[2]


def test_codemode_wins_and_spotlight_is_off(monkeypatch):
    _wire(monkeypatch, btype="build")
    L = lane(spotlight={"share": 1.0, "repos": ["repox"]}, codemode={"share": 1.0, "bin": "/opt/oc2/opencode"})
    task = {"id": "job-1", "opts": {}}
    _, _, _, env = worker._opencode_attempt(L, None, {}, task, "/tmp/x/repox", "do it")
    assert task["codemode"] == 1 and task["spotlight"] == 0
    assert not [k for k in env if k.startswith("SPOTLIGHT")]
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert cfg.get("plugin") is None and cfg["experimental"] == EXP


def test_box_job_never_in_the_arm(monkeypatch):
    _wire(monkeypatch, btype="build")
    L = lane(spotlight={"share": 1.0, "repos": ["repox"]})
    task = {"id": "job-1", "opts": {}, "box_only": True}
    _, _, _, env = worker._opencode_attempt(L, None, {}, task, "/tmp/x/repox", "do it")
    assert task["spotlight"] == 0 and task["codemode"] == 0
    assert not [k for k in env if k.startswith("SPOTLIGHT")]
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"]).get("plugin") is None


NODE_RUNNER = r"""
const fs = require("node:fs");
const path = require("node:path");
const dir = process.argv[2];
const plugin = process.argv[3];
import(plugin).then((m) => {
  const cases = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
  const out = cases.map((c) => { try { return m.safe(c.tool, c.args, dir) ? 1 : 0; } catch (e) { return 2; } });
  fs.writeFileSync(process.argv[5], JSON.stringify(out));
}).catch((e) => { fs.writeFileSync(process.argv[5], JSON.stringify([])); console.error(String(e)); process.exit(3); });
"""


def _node_safe(tmp_path, clone, cases):
    plug = tmp_path / "spotlight.mjs"
    plug.write_text(pathlib.Path(pools.SPOTLIGHT_PLUGIN).read_text())
    runner = tmp_path / "runner.cjs"
    runner.write_text(NODE_RUNNER)
    cases_file = tmp_path / "cases.json"
    cases_file.write_text(json.dumps(cases))
    out_file = tmp_path / "out.json"
    subprocess.run(["node", str(runner), str(clone), "file://" + str(plug), str(cases_file), str(out_file)],
                   check=True, capture_output=True, timeout=120)
    return json.loads(out_file.read_text())


def test_safe_accepts_and_refuses(tmp_path):
    root = tmp_path / "swarmtest"
    clone = root / "clone"
    outside = root / "outside"
    (clone / "sub").mkdir(parents=True)
    (outside).mkdir(parents=True)
    (clone / "a.txt").write_text("x")
    (outside / "secret.txt").write_text("s")
    (clone / "link").symlink_to(outside)
    (clone / "oklink").symlink_to(clone / "sub")
    (clone / "sub" / "b.txt").write_text("y")
    bash = [
        ("cat a.txt", 1), ("cat sub/../a.txt", 1), ("cat ./a.txt 2>&1", 1), ("cat a.txt 2>/dev/null", 1),
        ("cat a.txt | grep x", 1), ("cat a.txt && ls", 1), ("cd sub && ls", 1), ("cd oklink && ls", 1),
        ("ls|wc -l", 1), ("git log --oneline", 1), ("grep x a.txt", 1), ("head -5 a.txt | wc -l", 1),
        ("cat 'a.txt' | grep x", 1), ("cd", 1), ("cat a.txt 2>&1 | grep x", 1),
        ("cat link/secret.txt", 0), ("cat link", 0), ("cat ../outside/secret.txt", 0),
        ("cat " + str(outside / "secret.txt"), 0), ("find . -L", 0), ("ls -R", 0), ("find . --follow", 0),
        ("find . -exec rm {}", 0), ("cat a.txt > out", 0), ("cat a.txt < in", 0), ("cat a.txt >> out", 0),
        ("cat a.txt 2>err", 0), ("cat a.txt &> all", 0), ("cat a.txt; ls", 0), ("cat a$b", 0),
        ("cat `x`", 0), ("cat ~/x", 0), ("echo hi", 0), ("cat a.txt || ls", 0), ("cat a.txt &", 0),
        ("cd /etc", 0), ("cd ..", 0), ("ls && cd sub", 0), ("cd link", 0), ("cd ../outside", 0),
        ("cat a.txt\nls", 0), ("cat 'a;b'", 0), ("rg -L foo", 0), ("git log -p --follow", 0),
    ]
    cases = [{"tool": "bash", "args": {"command": c, "workdir": str(clone)}} for c, _ in bash]
    got = _node_safe(tmp_path, clone, cases)
    for (c, want), g in zip(bash, got):
        assert g == want, (c, want, g)
    nb = [
        ({"tool": "grep", "args": {"pattern": "x", "path": "a.txt"}}, 1),
        ({"tool": "grep", "args": {"pattern": "x", "path": "link/secret.txt"}}, 0),
        ({"tool": "grep", "args": {"pattern": "x", "path": "../outside/secret.txt"}}, 0),
        ({"tool": "grep", "args": {"pattern": "x", "path": str(outside / "secret.txt")}}, 0),
        ({"tool": "list", "args": {"path": "sub"}}, 1),
        ({"tool": "glob", "args": {"pattern": "*.txt", "path": "a.txt"}}, 1),
        ({"tool": "list", "args": {"path": "link"}}, 0),
        ({"tool": "grep", "args": {"pattern": "x", "path": "a.txt", "flags": ["-L"]}}, 0),
        ({"tool": "list", "args": {"path": "sub", "flag": "-R"}}, 0),
        ({"tool": "list", "args": {"path": "sub", "flag": "--follow"}}, 0),
        ({"tool": "list", "args": {"path": "sub", "workdir": str(outside)}}, 0),
        ({"tool": "bash", "args": {"command": "cat a.txt", "workdir": str(outside)}}, 0),
    ]
    got = _node_safe(tmp_path, clone, [{"tool": c["tool"], "args": c["args"]} for c, _ in nb])
    for (c, want), g in zip(nb, got):
        assert g == want, (c, want, g)
