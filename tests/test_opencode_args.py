"""Every OpenCode run carries its own title: no extra model call, and none to a paid default model."""
import json
from types import SimpleNamespace

from conftest import lane
from swarm.app import tools
from swarm.boxes import agent37 as sandbox_a37
from swarm.core import causes, pools, worker


def test_a_run_names_itself():
    for variant in (None, "low"):
        args = sandbox_a37.opencode_args("opencode/x-free", variant)
        assert args[args.index("--title") + 1] and args[args.index("-m") + 1] == "opencode/x-free"


def test_devin_model_header_and_fallback(swarm_stack, fake_bin, tmp_path):
    fake_bin.add("devin", 'echo "ARGS $@"')
    fake_bin.add("systemd-run",
                 'while [ $# -gt 0 ]; do\n'
                 '  case "$1" in\n'
                 '    --user|--scope|-q|--quiet) shift;;\n'
                 '    --unit|-p) shift 2;;\n'
                 '    --) shift; break;;\n'
                 '    -*) shift;;\n'
                 '    *) break;;\n'
                 '  esac\n'
                 'done\n'
                 'while [ "$(basename "$1")" = nice ] || [ "$(basename "$1")" = ionice ]; do\n'
                 '  shift; while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do [ "$1" = "-n" ] && shift 2 || shift; done\n'
                 'done\n'
                 'exec "$@"')
    fake_bin.add("ionice", 'while [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"')
    st = swarm_stack({"devin": lane(tool="devin", model="swe-2-1", light_model="swe-2-1", gateway="devin", cap=1,
                                    trailer_by_model={"swe-2-1": "Devin", "swe-2-1-max": "Devin Max"})})
    r = st.load("run")
    for m, want in (("swe-2-1-max", "swe-2-1-max"), ("evil; rm", r.R["lanes"]["devin"]["model"]), ("", r.R["lanes"]["devin"]["model"])):
        task = {"id": "tm", "cwd": str(tmp_path), "brief": "x\n", "opts": {"model": m} if m else {}}
        r.run("devin", task)
        assert f"--model {want} " in (st.root / "out" / "tm.devin.log").read_text(), (m, (st.root / "out" / "tm.devin.log").read_text())
    assert r.used_model("devin", {"opts": {"model": "swe-2-1"}})[0] == "swe-2-1"
    assert r.used_model("devin", {"opts": {}})[0] == r.R["lanes"]["devin"]["model"]


def test_model_limit_is_opt_in_and_reaches_custom_provider_models(monkeypatch):
    monkeypatch.setattr(pools, "_run", SimpleNamespace(zdr_lane=lambda L: False, zdr_headers=lambda L: {}))
    L = lane(model="fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex",
             models=["fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"],
             base_url="http://127.0.0.1:9/v1", key="/tmp/k", options={"reasoningEffort": "low"})
    mid = "accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"
    off = pools.pool_config(L)
    assert off["provider"]["fireworks"]["models"][mid] == {"options": {"reasoningEffort": "low"}}
    for bad in ({"context": 0, "output": 100}, {"context": True, "output": 100}, {"context": 100}, {}):
        assert "limit" not in pools.pool_config({**L, "limit": bad})["provider"]["fireworks"]["models"][mid]
    on = pools.pool_config({**L, "limit": {"context": 1048576, "output": 384000}})
    assert on["provider"]["fireworks"]["models"][mid] == {"options": {"reasoningEffort": "low"}, "limit": {"context": 1048576, "output": 384000}}


def test_argv_passes_model_effort_and_tier():
    codex = tools.of("codex")
    cmd = codex.command(tools.Job(codex, {"model": "gpt-6.3-astra", "bin": "my-codex", "service_tier": "priority"}, "-do it"))
    assert cmd[:4] == ["my-codex", "exec", "-m", "gpt-6.3-astra"]
    assert "model_reasoning_effort=low" in cmd and "service_tier=priority" in cmd
    high = codex.command(tools.Job(codex, {"model": "gpt-6.3-astra", "bin": "my-codex", "effort": "high"}, "-do it"))
    assert "model_reasoning_effort=high" in high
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
