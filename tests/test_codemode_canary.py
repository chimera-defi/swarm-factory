"""OpenCode 2 Code Mode canary: off by default, host jobs by an independent job-id hash, and its JSONL logs read by verdict/tokens/telemetry."""
import datetime as dt
import json
import pathlib
import sqlite3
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
from swarm.core import execute, pools, telemetry as T, telemetry_parse as tp, worker
from swarm.core.landing import ready

SAMPLE = (pathlib.Path(__file__).parent / "fixtures" / "oc2_sample.jsonl").read_text()
BATCH = "Every call is a full model turn; batch everything a decision needs into one script."
EXP = {"full_codemode": True, "codemode_repl": True, "codemode_shell_timeout": True}


def _wire_argv(monkeypatch):
    monkeypatch.setattr(execute, "_run", SimpleNamespace(sandbox_a37=agent37))


def test_share_zero_command_and_config_are_unchanged(monkeypatch):
    _wire_argv(monkeypatch)
    L = {"model": "m/flex", "options": {"reasoningEffort": "low"}, "tool": "opencode"}
    off = {**L, "codemode": {"share": 0.0, "bin": "/opt/oc2/opencode"}}
    a = worker._opencode_attempt(off, None, {}, {"id": "job-1", "opts": {}}, "/w", "brief")
    b = worker._opencode_attempt(L, None, {}, {"id": "job-1", "opts": {}}, "/w", "brief")
    assert a == b
    assert execute.opencode_argv("m/flex", None, "/w", "brief", None) == ["opencode", *agent37.opencode_args("m/flex", None), "--dir", "/w", "brief"]
    assert pools.pool_env_attempt(L)["OPENCODE_CONFIG_CONTENT"] == pools.pool_env_attempt(L, None, False)["OPENCODE_CONFIG_CONTENT"]
    assert "experimental" not in json.loads(pools.pool_env_attempt(L)["OPENCODE_CONFIG_CONTENT"])


def test_share_one_host_uses_oc2_codemode_and_keeps_1x_settings(monkeypatch):
    _wire_argv(monkeypatch)
    binp = "/opt/oc2/node_modules/@opencode/cli-linux-x64/bin/opencode"
    L = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex", "options": {"reasoningEffort": "low"}, "tool": "opencode",
         "codemode": {"share": 1.0, "bin": binp}}
    task = {"id": "job-1", "opts": {}}
    model, variant, cmd, env = worker._opencode_attempt(L, None, {}, task, "/w", "do it")
    assert model == L["model"] and task["codemode"] == 1
    assert cmd == [binp, "run", "--standalone", "--auto", "--format", "json", "-m", L["model"] + "#low", "do it\n\n" + BATCH]
    one = json.loads(pools.pool_env_attempt(L)["OPENCODE_CONFIG_CONTENT"])
    two = json.loads(pools.pool_env_attempt(L, None, True)["OPENCODE_CONFIG_CONTENT"])
    assert two["experimental"] == EXP
    for k in ("permission", "tool_output", "instructions", "provider"):
        assert two[k] == one[k]
    assert two["tool_output"]["max_bytes"] == 16000 and two["provider"]["fireworks"]["models"]["accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"] == {"options": {"reasoningEffort": "low"}}
    box_task = {"id": "job-1", "opts": {}, "box_only": True}
    _, _, box_cmd, box_env = worker._opencode_attempt(L, None, {}, box_task, "/w", "do it")
    assert box_cmd == execute.opencode_argv(L["model"], None, "/w", "do it", None) and box_task["codemode"] == 0
    assert "experimental" not in json.loads(box_env["OPENCODE_CONFIG_CONTENT"])


def test_codemode_config_sets_exa_websearch_and_plain_config_does_not():
    L = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"}
    assert pools.pool_config(L, codemode=True)["websearch"] == {"provider": "exa"}
    assert "websearch" not in pools.pool_config(L)
    assert "websearch" not in pools.pool_config(L, codemode=False)


def test_codemode_env_carries_exa_websearch_to_the_run(monkeypatch):
    """The env worker hands a Code Mode job carries websearch.exa: OpenCode 2 then skips its interactive
    Web Search provider ask, which a headless run cancels. A non-arm job's env has no such key."""
    _wire_argv(monkeypatch)
    binp = "/opt/oc2/node_modules/@opencode/cli-linux-x64/bin/opencode"
    L = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex", "options": {"reasoningEffort": "low"}, "tool": "opencode",
         "codemode": {"share": 1.0, "bin": binp}}
    _, _, _, env = worker._opencode_attempt(L, None, {}, {"id": "job-1", "opts": {}}, "/w", "do it")
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["websearch"] == {"provider": "exa"}
    _, _, _, plain = worker._opencode_attempt({**L, "codemode": {"share": 0.0, "bin": binp}}, None, {}, {"id": "job-1", "opts": {}}, "/w", "do it")
    assert "websearch" not in json.loads(plain["OPENCODE_CONFIG_CONTENT"])


def test_hash_is_stable_independent_and_host_only():
    L = lane(codemode={"share": 0.5, "bin": "/opt/oc2/opencode"})
    ids = [f"job-{i}" for i in range(200)]
    picked = {i for i in ids if pools.codemode_arm(L, i)}
    assert 60 <= len(picked) <= 140
    assert picked == {i for i in ids if pools.codemode_arm(L, i)}
    assert all(bool(pools.codemode_arm(L, i)) == bool(pools.codemode_arm(L, i + "-cont")) for i in ids[:20])
    from swarm.core import prompt
    frames = {i for i in ids if prompt.ab_on(i, 0.5)}
    assert frames and picked != frames
    assert pools.codemode_arm(lane(codemode={"share": 1.0, "bin": "/x"}), "j", box=True) is None
    assert pools.codemode_arm(L, "j", box=True) is None


def test_oc2_jsonl_readers_verdict_tokens_outcome():
    final = ready.final_message(SAMPLE)
    assert final.startswith("Updated `field()`/`attrib()`")
    assert final == tp.oc2_final(SAMPLE) and len(final) > 100
    j = json.dumps({"type": "text", "timestamp": 1, "sessionID": "s1", "part": {"messageID": "m1", "type": "text", "text": "all read\nVERDICT: land"}}) + "\n"
    assert ready.parse_verdict(j) == "land" and ready.review_outcome(j)[0] == "land"
    assert T.has_verdict(j)
    u = tp.oc2_usage(SAMPLE)
    assert (u["inp"], u["out"], u["reason"], u["cr"], u["cw"], u["cache"], u["steps"]) == (32016, 2822, 3432, 309830, 0, 309830, 17)
    assert tp.oc2_plain(SAMPLE).startswith("Updated `field()`/`attrib()`")
    assert tp.clean_lines(SAMPLE)[-1].startswith("Updated `field()`/`attrib()`")
    assert tp.last_error(SAMPLE).startswith("Updated `field()`/`attrib()`")


def test_ingest_reads_oc2_log_tokens_and_arm(tmp_path, monkeypatch):
    root = tmp_path
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir()
    NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    LANES = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 3, "plan_usd": 30, "plan_period": "month", "billing": "plan"}}
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    (root / "done" / "j.md").write_text("cwd: /w\nlane: fw\nfix it\n")
    (root / "STATUS.tsv").write_text("2026-12-20T11:40Z\tfw\tj\tstart\n2026-12-20T11:50Z\tfw\tj\tok\tcommits=1 sha=abc\t600s\tj.fw.log\n")
    (root / "out" / "j.fw.log").write_text(SAMPLE)
    st = dt.datetime(2026, 12, 20, 11, 40, tzinfo=dt.timezone.utc)
    (root / "out" / "j.fw.json").write_text(json.dumps({"started": st.timestamp(), "model_eff": "fireworks/x", "boost": 0, "variant": None,
        "speed": "", "cap": 3, "running": 1, "price_mult": 1.0, "load": 0.1, "where_run": "host", "model_pin": "", "frame": "", "surge": 0, "codemode": 1}))
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "none.db") == 1
    con = sqlite3.connect(root / "telemetry.db")
    try:
        row = con.execute("SELECT tokens_in, tokens_out, tok_in_fresh, tok_cache_read, tok_output, tok_reasoning, cost_source, list_usd FROM jobs WHERE job='j'").fetchone()
        assert row[:6] == (32016, 6254, 32016, 309830, 2822, 3432), row
        assert row[6] == "plan" and abs(row[7] - 0.0061536) < 1e-9
        assert con.execute("SELECT codemode FROM job_settings WHERE job='j'").fetchone() == (1,)
    finally:
        con.close()


def test_smoke_local_stub_cwd_config_rules_tokens_tools(tmp_path, monkeypatch):
    """Smoke the OpenCode 2 path with a local stub (no provider): cwd, config/rules, tokens and tool calls reach telemetry."""
    work = tmp_path / "work" / "job"; work.mkdir(parents=True)
    seen = tmp_path / "stub.json"
    stub = tmp_path / "oc2stub"
    stub.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
open(os.environ["STUB_OUT"], "w").write(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:],
    "cfg": json.loads(os.environ["OPENCODE_CONFIG_CONTENT"]), "disable": os.environ.get("OPENCODE_DISABLE_CLAUDE_CODE")}))
sid = "ses_stub"
for ev in (
    {"type": "step_start", "timestamp": 1, "sessionID": sid, "part": {"messageID": "m1", "type": "step-start"}},
    {"type": "tool_use", "timestamp": 2, "sessionID": sid, "part": {"messageID": "m1", "type": "tool", "id": "call_1", "tool": "execute", "state": {"status": "completed", "input": {"code": "1"}, "output": "ok"}}},
    {"type": "text", "timestamp": 3, "sessionID": sid, "part": {"messageID": "m1", "type": "text", "text": "done\\nVERDICT: ok"}},
    {"type": "step_finish", "timestamp": 4, "sessionID": sid, "part": {"messageID": "m1", "tokens": {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 40, "write": 0}}, "cost": 0.01}},
):
    print(json.dumps(ev))
''')
    stub.chmod(0o755)
    L = {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex", "options": {"reasoningEffort": "low"}, "tool": "opencode",
         "codemode": {"share": 1.0, "bin": str(stub)}}
    task = {"id": "job-1", "opts": {}}
    model, _, cmd, env = worker._opencode_attempt(L, None, {}, task, str(work), "do the thing\nRules: keep tests.")
    assert task["codemode"] == 1 and model == L["model"]
    p = subprocess.run(cmd, cwd=work, env={**env, "STUB_OUT": str(seen)}, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    r = json.loads(seen.read_text())
    assert r["cwd"] == str(work)
    assert r["disable"] == "1" and "do the thing" in r["argv"][-1] and BATCH in r["argv"][-1]
    assert r["cfg"]["experimental"] == EXP and r["cfg"]["instructions"] == ["CLAUDE.md"]
    assert r["cfg"]["permission"] == {"websearch": "allow"} and r["cfg"]["tool_output"] == {"max_bytes": 16000}
    assert r["cfg"]["provider"]["fireworks"]["models"][L["model"].split("/", 1)[1]] == {"options": {"reasoningEffort": "low"}}
    u = tp.oc2_usage(p.stdout)
    assert (u["tool_calls"], u["steps"]) == (1, 1)
    root = tmp_path / "state2"
    for n in ("done", "out", "taken", "queue", "work"):
        (root / n).mkdir(parents=True, exist_ok=True)
    LANES = {"fw": {"model": "fireworks/x", "gateway": "fireworks", "cap": 3, "plan_usd": 30, "plan_period": "month", "billing": "plan"}}
    (root / "routing.json").write_text(json.dumps({"lanes": LANES}))
    (root / "done" / "job-1.md").write_text("cwd: /w\nlane: fw\nfix it\n")
    (root / "out" / "job-1.fw.log").write_text(p.stdout)
    (root / "STATUS.tsv").write_text("2026-12-20T11:40Z\tfw\tjob-1\tstart\n2026-12-20T11:50Z\tfw\tjob-1\tok\tcommits=1 sha=abc\t600s\tjob-1.fw.log\n")
    st = dt.datetime(2026, 12, 20, 11, 40, tzinfo=dt.timezone.utc)
    (root / "out" / "job-1.fw.json").write_text(json.dumps({"started": st.timestamp(), "model_eff": "fireworks/x", "boost": 0, "variant": None,
        "speed": "", "cap": 3, "running": 1, "price_mult": 1.0, "load": 0.1, "where_run": "host", "model_pin": "", "frame": "", "surge": 0, "codemode": 1}))
    NOW = dt.datetime(2026, 12, 20, 12, 0, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    assert T.ingest(NOW, LANES, db=root / "none.db") == 1
    con = sqlite3.connect(root / "telemetry.db")
    try:
        row = con.execute("SELECT tokens_in, tokens_out, tok_cache_read, tool_calls FROM jobs WHERE job='job-1'").fetchone()
        assert row == (100, 25, 40, 1), row
        assert con.execute("SELECT codemode FROM job_settings WHERE job='job-1'").fetchone() == (1,)
    finally:
        con.close()
