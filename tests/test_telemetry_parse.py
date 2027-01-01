"""Moved telemetry text/log parsing: direct behavior, flat-module patches, and kept wording differences."""
import datetime as dt
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry_parse as P


def test_parse_text_helpers_direct():
    assert P.clean_lines("a\x1b[31mred\x1b[0m \n\x00\nb") == ["ared", "b"]
    assert P.noop_subcause("noop", "", "Error: model_reply_empty", "") == "model_stopped"
    assert P.noop_subcause("noop", "", "Ran 2 tests\nFAILED", "") == "tests_failed_no_commit"
    assert P.noop_subcause("noop", "", "could not find the file", "") == "report_only"
    assert P.noop_subcause("noop", "", "ran fine, all good", "") == "no_change_requested"
    assert P.concurrent_error('timestamp=t level=ERROR run=1 message="stream error" providerID=p modelID=m error="Too many concurrent"', "p/m").endswith('Too many concurrent"')
    assert P.concurrent_error('timestamp=t level=ERROR run=1 message="stream error" providerID=other modelID=m error="Too many concurrent"', "p/m") == ""


def test_parse_classify_and_kept_causes_difference():
    assert P.classify("bad brief", "empty task", "", "j") == ("empty_task", "brief")
    assert P.classify("bad brief", "cwd is not a directory: /nope", "", "j") == ("cwd_missing", "brief")
    assert P.classify("fail rc=1", "no-change", "Error: model_call_unavailable", "j") == ("model_unavailable", "provider")
    assert P.classify("fail rc=1", "", "HTTP 403 Forbidden", "j") == ("forbidden_403", "provider")
    assert P.classify("fail key-in-diff", "branch reset to base", "", "j") == ("key_in_diff", "swarm")
    assert P.classify("fail priv-report-in-diff", "branch reset to base", "no such file", "j") == ("priv_report_in_diff", "brief")
    assert P.classify("fail rc=1", "no-change", "grep STATUS.tsv: fail key-in-diff", "j") != ("key_in_diff", "swarm")
    # causes.auth accepts "authentication failed"; telemetry's wording never did, so its result is kept.
    assert P.classify("fail rc=1", "", "authentication failed", "j") == ("crash", "lane")


def test_a_sigterm_kill_is_a_stop_not_a_crash_and_a_lane_crash_stays_with_the_lane():
    """A kill by the swarm's restart/stop is requeue/stopped, never crash/swarm; a bare lane-process exit is the lane's own crash."""
    from swarm.core import causes
    assert P.classify("fail rc=-15", "", "", "j") == ("stopped_requeued", "restart")
    assert P.classify("fail rc=143", "", "Terminated", "j") == ("stopped_requeued", "restart")
    assert P.classify("fail rc=-15", "", "", "j", sigterm_self=True) == ("cancelled", "self")
    assert P.classify("fail rc=1", "", "service stopped, continue", "j") == ("stopped_requeued", "restart")
    assert P.classify("fail rc=1", "", "", "j") == ("crash", "lane")
    assert P.classify("fail rc=139", "", "", "j") == ("crash", "lane")
    assert causes.classify_error("", rc=-15) == "killed_sigterm"
    assert causes.classify_error("", rc=143) == "killed_sigterm"


def test_a_committed_private_report_is_the_jobs_own_act_not_a_swarm_bug():
    """ka-keyday-timer-1226 committed priv_reports/<job>.md with git add -f although the prompt forbids it and worker.drop_report strips it; blame the brief/job, not swarm."""
    assert P.classify("fail priv-report-in-diff", "branch reset to base", "", "ka-keyday-timer-1226") == ("priv_report_in_diff", "brief")


def test_opencode_outer_errors_and_sigkill_are_not_worker_crashes():
    """OpenCode's own stderr line sits outside the JSONL events; a provider timeout or memory-cap SIGKILL is not a swarm crash."""
    event = '{"type":"step_start","timestamp":1,"sessionID":"s","part":{"id":"p","messageID":"m","sessionID":"s","type":"step-start"}}'
    outer = ('timestamp=2026-12-27T12:11:08.569Z level=ERROR run=ec76b0a3 message="stream error" providerID=fireworks '
             'modelID=accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex error.error="ProviderHeaderTimeoutError: '
             'Provider response headers timed out after 300000ms"')
    plain = P.oc2_plain(event + "\n" + outer + "\n")
    assert outer in plain
    for detail in ("commits=4 sha=1cf29ad dirty=0 model=fireworks/x", "no-change"):
        assert P.classify("fail rc=1", detail, plain, "j") == ("server_5xx", "provider")
    sigkill = "Error: Agent connection lost: agent exited (signal: 9 (SIGKILL))"
    assert P.classify("fail rc=1", sigkill, sigkill, "j") == ("oom", "host")
    from swarm.core import causes
    assert causes.classify_error(sigkill, rc=1) == "oom"


def test_a_sigkill_takes_the_cause_its_text_shows_but_real_oom_stays_oom():
    """rc=-9/137 is the swarm cap only when the text says memory; timeout, operator stop and box reboot keep their own cause."""
    from swarm.core import causes
    assert P.classify("fail rc=-9", "", "Provider response headers timed out after 300000ms", "j") == ("gateway_timeout", "provider")
    assert P.classify("fail rc=137", "", "", "j") == ("oom", "host")
    assert P.classify("fail rc=-9", "commits=2 sha=abc", "Error: Agent connection lost: agent exited (signal: 9 (SIGKILL))", "j") == ("oom", "host")
    assert P.classify("fail rc=-9", "killed at the 4G memory cap; requeued", "", "j") == ("oom", "host")
    assert P.classify("fail rc=1", "", "Out of memory: Killed process 123 (python)", "j") == ("oom", "host")
    assert P.classify("fail rc=-9", "cancelled: operator stop", "", "j") == ("cancelled", "self")
    assert P.classify("fail rc=-9", "", "box rebooted while the job ran", "j") == ("sandbox_error", "swarm")
    assert P.classify("fail rc=-9", "", "sandbox agent37 box rc=-9\n", "j") == ("sandbox_error", "swarm")
    assert P.classify("fail rc=1", "", "test_oom_rules: 1 passed\n", "j") == ("crash", "lane")   # prose mentioning oom is not a kill
    assert P.classify("fail rc=1", "", "Error: operation cancelled: deadline exceeded", "j") == ("cancelled", "provider")   # a provider cancel is counted, not dropped as self
    assert P.classify("fail rc=1", "", "run the golden file by hand", "j") == ("crash", "lane")   # mere prose "by hand" is not an operator stop
    assert causes.classify_error("cancelled: operator stop", rc=-9) == "cancelled"
    assert causes.classify_error("box rebooted", rc=-9) == "box_error"
    assert causes.classify_error("timed out", rc=-9) == "timeout"
    assert causes.classify_error("killed at the 4G memory cap", rc=-9) == "oom"
    assert causes.classify_error("test_oom_rules: 1 passed", rc=1) == "other"


def test_a_cancel_is_not_a_restart():
    assert P.classify("stopped", "cancelled: stop", "", "j") == ("cancelled", "self")
    assert P.classify("stopped", "some other stop", "", "j") == ("stopped_requeued", "restart")


def test_a_service_stop_receipt_is_a_by_design_restart_not_a_failure():
    """the graceful restart/deploy drain receipts (WIP saved, requeue or -cont) are by design, not failures."""
    assert P.classify("stopped", "requeued saved: none age=1001s", "", "j") == ("restart_stopped", "restart")
    assert P.classify("stopped", "cont queued saved: commits=2", "", "j") == ("restart_stopped", "restart")
    assert P.classify("stopped", "parked cont cap saved: none", "", "j") == ("restart_stopped", "restart")
    assert P.classify("stopped", "provider-retry 1/2", "", "j") == ("provider_retry", "provider")
    assert P.classify("stopped", "cmd_zdr_no_providers -> godeepseek", "", "j") == ("provider_retry", "provider")
    assert P.classify("stopped", "model not found -> vercel", "", "j") == ("provider_retry", "provider")
    assert P.classify("stopped", "session kept", "", "j") == ("stopped_requeued", "restart")


def test_a_bare_timeout_is_a_provider_stall_not_a_swarm_bug():
    """rc=124 with no gateway/rate/5xx line: the swarm-side timeout causes surface as provider lines (0a25acfe), so a bare timeout is blamed on the provider and spawns no fix-swarm brief."""
    assert P.classify("fail rc=124", "", "", "j") == ("job_timeout", "provider")
    assert P.classify("fail rc=124", "", "stalled-no-output", "j") == ("job_timeout", "provider")
    assert P.classify("fail rc=124", "", "HTTP 504 gateway timeout", "j") == ("gateway_timeout", "provider")


def test_box_and_hamster_sandbox_failures_are_not_worker_crashes():
    """A failed box job and hamster delivery failures have real causes; only bare unknown rc failures stay crash."""
    assert P.classify("fail rc=1", "", "sandbox agent37 urws12as08 rc=1\n", "j") == ("sandbox_error", "swarm")
    assert P.classify("fail rc=1", "", "sandbox devin dev-9 rc=1\n", "j") == ("sandbox_error", "swarm")
    assert P.classify("fail rc=1", "", 'hamster: sandbox ask started no thread: {"status": "completed"}', "j") == ("sandbox_error", "swarm")
    assert P.classify("fail rc=1", "", 'hamster: ask 56def ended input_required: {"kind": "question"}', "j") == ("input_required", "swarm")
    assert P.classify("fail rc=1", "", "sandbox agent37 box rc=1\nHTTP 403 Forbidden", "j") == ("forbidden_403", "provider")


def test_a_zen_free_usage_limit_is_a_rate_limit_not_billing_402():
    from swarm.core import causes
    real = ('timestamp=2026-12-28T05:44:16.209Z level=ERROR run=e633e69b message="stream error" providerID=opencode '
            'modelID=deepseek-v4.1-flash-free error.error="AI_APICallError: Free usage limit reached. This workspace has OpenCode Go"')
    assert P.classify("fail rc=1", "", real, "j") == ("rate_limit_429", "provider")
    assert P.classify("quota", "", "HTTP 402 " + real, "j") == ("rate_limit_429", "provider")
    assert causes.classify_error(real) == "rate_limit_429"
    assert P.classify("fail rc=1", "", "Error: HTTP 402 insufficient credit", "j") == ("billing_402", "provider")


def test_report_prose_is_not_a_tool_error():
    """A failed run whose report mentions config/snapshot words is not a tool error; real tool failures still are."""
    for text in (
        "Full suite run uv run python -m pytest tests -q: 2059 passed; only config and snapshot fixtures changed\n",
        "No temporary files, network calls, orders; config notes left as found\n",
    ):
        assert P.classify("fail rc=1", "", text, "j") != ("tool_error", "swarm"), text
    assert P.classify("fail rc=2", "", "", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "Error: no such file or directory\n", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "Error: invalid config\n", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "TypeError: Object is not JSON serializable\n", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "RuntimeError: snapshot 123 bytes over 456\n", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "RuntimeError: upload size not reached: agent37 halted\n", "j") == ("tool_error", "swarm")
    assert P.classify("fail rc=1", "", "bad paths: foo\n", "j") == ("tool_error", "swarm")


def test_a_blocked_gate_failure_is_not_a_tool_error_quoted_in_its_report():
    """A failed blocked gate is a blocked report/brief, even when its log tail quotes a test's rc=2 or no-such-file prose."""
    msg = "lane-review: cannot attach image (symlink or not PNG/JPEG):\nrc=2\n"
    assert P.classify("fail blocked", "- `uv run ...`", msg, "j") == ("blocked", "brief")
    assert P.classify("fail blocked", "No such file or directory", "provider related report prose\n", "j") == ("blocked", "brief")


def test_a_prerun_refusal_is_not_a_tool_error():
    """A pre-run refusal (no tool ran, no out log) keeps its own cause and blame instead of tool_error/swarm."""
    assert P.classify("fail zdr_refused", "-", "", "j") == ("zdr_refused", "provider")
    assert P.classify("fail missing tool opencode: npm install -g opencode-ai", "-", "", "j") == ("missing_tool", "host")
    assert P.classify("fail no systemd user session: `systemd-run --user` does not work here", "-", "", "j") == ("missing_systemd", "host")
    assert P.classify("fail token_cap", "30 >= 30 tokens", "", "j") == ("token_cap", "lane")
    assert P.classify("fail cost_cap", "$1.20 > job_usd $1", "", "j") == ("cost_cap", "lane")
    assert P.classify("fail rc=2", "", "command not found\n", "j") == ("tool_error", "swarm")   # a real tool failure keeps its class


def test_a_box_header_with_job_output_does_not_hide_the_real_cause():
    """A box header marks a delivery failure only when the log has no job output; quota output and test results keep their own cause."""
    assert P.classify("quota", "no-change", "sandbox ssh job1 rc=1\nrunning the brief hit its quota\n", "j") == ("billing_402", "provider")
    assert P.classify("fail rc=1", "", "sandbox ssh job1 rc=1\n8 failed, 1508 passed in 740s\n", "j") != ("sandbox_error", "swarm")


def test_parse_media_receipt_and_roots(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    assert P.media_receipt("x-cont", tmp_path) is None
    (tmp_path / "out" / "x.media.receipt.json").write_text('{"booked_usd": 0}')
    assert P.media_receipt("x-cont", tmp_path) == {"booked_usd": 0}
    monkeypatch.setattr(P, "ROOT", tmp_path)
    started = dt.datetime(2026, 12, 20, 11, 0, tzinfo=dt.timezone.utc)
    (tmp_path / "out" / "j.fw.json").write_text('{"started": %s}' % started.timestamp())
    assert P.settings_of("j", "fw", started) == {"started": started.timestamp()}
    (tmp_path / "out" / "j.fw.log").write_text("sandbox agent37 box\nbox-resources mem_kb=10 cpu_s=2.5 t0=0\n")
    assert P.box_res("j", "fw", dt.datetime.fromtimestamp(0, dt.timezone.utc)) == {"box_mem_peak_kb": 10, "box_cpu_s": 2.5}
    assert P.box_res("j", "fw", dt.datetime.fromtimestamp(3600, dt.timezone.utc)) is None


def test_ssh_header_log_gives_tokens_speed_and_resources(tmp_path):
    t0 = 1700000000
    start = dt.datetime.fromtimestamp(t0 - 60, dt.timezone.utc)
    end = dt.datetime.fromtimestamp(t0 + 60, dt.timezone.utc)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "j.fw.log").write_text(
        "sandbox ssh box-1 rc=0\n"
        f"box-speed tps=50.0 t0={t0}\n"
        f"box-tokens in=100 out=20 cache=5 cr=4 cw=1 reason=3 model=fireworks/x variant=high gen_ms=400 gen_tok=20 t0={t0}\n"
        f"box-resources mem_kb=2048 cpu_s=12.5 t0={t0}\n")
    assert P.box_tokens("j", "fw", start, end, root=tmp_path) == (100, 20)
    assert P.box_tps("j", "fw", start, end, root=tmp_path) == 50.0
    assert P.box_res("j", "fw", start, end, root=tmp_path) == {"box_mem_peak_kb": 2048, "box_cpu_s": 12.5}


def test_flat_module_patches_reach_moved_code(tmp_path, monkeypatch):
    from swarm.core import telemetry as T
    monkeypatch.setattr(T, "ROOT", tmp_path)
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(T, "scrub", lambda s: "patched:" + s)
    assert T.last_error("boom") == "patched:boom"
    monkeypatch.setattr(T, "_base", lambda tid: "base")
    st = en = dt.datetime.fromtimestamp(0, dt.timezone.utc)
    rec = {"ts": 0, "project": "p base", "cwd": "", "path": "", "session": ""}
    assert T.claude_job_records([rec], "j1", st, en) == [rec]
    monkeypatch.setattr(T, "_base", lambda tid: "missing")
    assert T.claude_job_records([rec], "j1", st, en) == []
    (tmp_path / "out" / "j1.fw.json").write_text('{"started": %s}' % st.timestamp())
    assert T.settings_of("j1", "fw", st) == {"started": st.timestamp()}


def test_job_cost_per_billing_class():
    plan = {"billing": "plan", "plan_usd": 5, "plan_period": "month"}
    payg = {"billing": "payg", "price_in": 0.12, "price_out": 0.48}
    assert P.job_cost(plan, 1000, 1000, 7.33) == (0.0, "plan", 7.33)   # a flat plan's list price is never cash
    assert P.job_cost({"billing": "free"}, 1000, 1000, 2.0) == (0.0, "free", 2.0)
    assert P.job_cost(payg, 1_000_000, 0, 3.0) == (3.0, "reported", 3.0)
    assert P.job_cost(payg, 1_000_000, 1_000_000, None) == (0.6, "estimated", None)
    assert P.job_cost(None, 1, 1, 0) == (None, "unknown", None)


def test_claude_records_streams_transcripts(tmp_path, monkeypatch):
    pdir = tmp_path / "proj-a"
    pdir.mkdir(parents=True)
    line = P.json.dumps({
        "type": "assistant", "timestamp": "2026-12-20T10:01:00Z", "sessionId": "s1",
        "message": {"id": "m1", "role": "assistant", "model": "claude-sonnet-4-6",
                    "usage": {"input_tokens": 10, "output_tokens": 20}},
    })
    (pdir / "s1.jsonl").write_text(line + "\n")
    def boom(*a, **k):
        raise AssertionError("Transcript must be streamed, not read whole")
    P.claude_rate("m")   # the config is read once, before
    monkeypatch.setattr(pathlib.Path, "read_text", boom)
    recs = P._claude_records(projects=tmp_path, max_age_d=9999)
    assert len(recs) == 1 and recs[0]["input_tokens"] == 10 and recs[0]["output_tokens"] == 20


def test_claude_projects_checkout_root_falls_through(tmp_path, monkeypatch):
    home = tmp_path / "home"; (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setattr(P, "HOME", home)
    root = tmp_path / "swarm"; (root / ".claude" / "worktrees").mkdir(parents=True)   # a checkout root, never the transcript store
    assert P._claude_projects(root=root) == home / ".claude" / "projects"
    plain = tmp_path / "plain"; plain.mkdir()
    assert P._claude_projects(root=plain) == plain
    withproj = tmp_path / "withproj"; (withproj / ".claude" / "projects").mkdir(parents=True)
    assert P._claude_projects(root=withproj) == withproj / ".claude" / "projects"
    (root / "projects").mkdir()
    assert P._claude_projects(root=root) == root / "projects"


def test_concurrent_limit_reads_the_providers_own_limit():
    assert P.concurrent_limit("Error: Too many concurrent requests for this model (limit: 4). Try again shortly.") == 4
    assert P.concurrent_limit("timestamp=x level=ERROR message=\"stream error\" Too many concurrent requests for this model (limit: 2).") == 2
    assert P.concurrent_limit("HTTP 429 rate limit reached") is None
    assert P.concurrent_limit("payment required (limit: 402)") is None


def test_concurrent_limit_own_takes_only_this_jobs_provider_line():
    log = ('timestamp=x level=ERROR message="stream error" providerID=other modelID=other Too many concurrent requests for this model (limit: 2)\n'
           'timestamp=y level=ERROR message="stream error" providerID=p modelID=m Too many concurrent requests for this model (limit: 4)\n')
    assert P.concurrent_limit_own(log, "p/m") == 4, "the foreign provider's quoted line before this job's own must not win"
    bigger = log + 'timestamp=z level=ERROR message="stream error" providerID=other modelID=other Too many concurrent requests for this model (limit: 8)\n'
    assert P.concurrent_limit_own(bigger, "p/m") == 4, "a foreign larger N must not disable the clamp"
    assert P.concurrent_limit_own(log, "other/other") == 2
    assert P.concurrent_limit_own("Too many concurrent requests for this model (limit: 4)\n", "p/m") == 4, "no providerID-tagged line anywhere: the bare own quote still counts"
    tagged = 'timestamp=q level=ERROR message="stream error" providerID=other modelID=other free usage\nToo many concurrent requests for this model (limit: 4)\n'
    assert P.concurrent_limit_own(tagged, "p/m") is None, "provider-tagged foreign lines: a bare quote after them never counts"
    assert P.concurrent_limit_own(log, "/m") is None and P.concurrent_limit_own(log, "p/") is None
    two = log + 'timestamp=w level=ERROR message="stream error" providerID=p modelID=m Too many concurrent requests for this model (limit: 6)\n'
    assert P.concurrent_limit_own(two, "p/m") == 6, "the newest own line wins"

# merged from test_927_codex_toolcalls.py
"""tool_calls from the codex rollout that already matches the job (fake homes only, no network)."""
import datetime as _927codextoolcalls_dt, json, pathlib as _927codextoolcalls_pathlib, sys as _927codextoolcalls_sys

ROOT = _927codextoolcalls_pathlib.Path(__file__).resolve().parent.parent
_927codextoolcalls_sys.path.insert(0, str(ROOT / "src"))

from swarm.core import telemetry_parse as TP

NOW = _927codextoolcalls_dt.datetime(2026, 12, 27, 10, 0, tzinfo=_927codextoolcalls_dt.timezone.utc)


def _rollout(home, day, name, meta, lines):
    d = home / ".codex" / "sessions" / day
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("\n".join(json.dumps(x) for x in [meta] + lines) + "\n")
    return p


def _meta(cwd, sha=None, ts="2026-12-27T10:00:00Z"):
    git = {"commit_hash": sha} if sha else {}
    return {"timestamp": ts, "type": "session_meta",
            "payload": {"id": "abc", "timestamp": ts, "cwd": cwd, "source": "exec", "git": git}}


def _item(typ):
    return {"timestamp": "2026-12-27T10:01:00Z", "type": "response_item", "payload": {"type": typ, "id": "x"}}


def test_codex_rollout_tool_calls_fill(tmp_path, monkeypatch):
    monkeypatch.setattr(TP, "HOME", tmp_path)
    st, en = NOW - _927codextoolcalls_dt.timedelta(minutes=5), NOW + _927codextoolcalls_dt.timedelta(minutes=10)
    _rollout(tmp_path, "2026/12/27", "rollout-2026-12-27T10-00-00-abc.jsonl", _meta("/w", "deadbeef"),
             [_item("custom_tool_call"), _item("custom_tool_call_output"), _item("message"), _item("function_call")])
    vals = TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert vals["tool_calls"] == 2, vals
    # an empty rollout carries no response item: no count, never a zero
    _rollout(tmp_path, "2026/12/27", "rollout-2026-12-27T11-00-00-abc.jsonl", _meta("/w2", ts="2026-12-27T11:00:00Z"), [])
    st2, en2 = NOW + _927codextoolcalls_dt.timedelta(hours=1) - _927codextoolcalls_dt.timedelta(minutes=5), NOW + _927codextoolcalls_dt.timedelta(hours=1, minutes=10)
    nodata = TP.codex_job_vals("j2", "codex", st2, en2, cwd="/w2")
    assert nodata == {"usage_note": "no-data: codex rollout exposes no token usage"}, nodata
    # a rollout that matched nothing stays a note only
    assert TP.codex_job_vals("j3", "codex", st, en, cwd="/other").get("tool_calls") is None


def test_non_dict_response_item_payload_is_not_counted_or_raised(tmp_path):
    import pytest
    p = tmp_path / "rollout-2026-12-27T12-00-00-abc.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in [
        {"type": "response_item", "payload": {"type": "custom_tool_call", "id": "x"}},
        {"type": "response_item", "payload": "not-a-dict"},
        {"type": "response_item", "payload": ["also", "not", "a", "dict"]},
    ]) + "\n")
    assert TP.codex_rollout_calls(p) == 1

# merged from test_codex_tokens_1227.py
"""fx-codex-tokens: codex job tokens from its rollout files (fake homes only, no network)."""
import datetime as _codextokens1227_dt, json as _codextokens1227_json, pathlib as _codextokens1227_pathlib, sys as _codextokens1227_sys

_codextokens1227_ROOT = _codextokens1227_pathlib.Path(__file__).resolve().parent.parent
_codextokens1227_sys.path.insert(0, str(_codextokens1227_ROOT / "src"))

from swarm.core import telemetry_parse as _codextokens1227_TP
from swarm.core.telemetry_schema import NO_USAGE_TOOLS

_codextokens1227_NOW = _codextokens1227_dt.datetime(2026, 12, 27, 10, 0, tzinfo=_codextokens1227_dt.timezone.utc)


def _codextokens1227_rollout(home, day, name, meta, lines):
    d = home / ".codex" / "sessions" / day
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("\n".join(_codextokens1227_json.dumps(x) for x in [meta] + lines) + "\n")
    return p


def _codextokens1227_meta(cwd, sha=None, ts="2026-12-27T10:00:00Z"):
    git = {"commit_hash": sha} if sha else {}
    return {"timestamp": ts, "type": "session_meta",
            "payload": {"id": "abc", "timestamp": ts, "cwd": cwd, "source": "exec", "git": git}}


def _token_count(inp, cached, cw, out, reason):
    u = {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": cw,
         "output_tokens": out, "reasoning_output_tokens": reason, "total_tokens": inp + out + reason}
    return {"timestamp": "2026-12-27T10:05:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": u}}}


def test_codex_rollout_tokens_ingest_and_matching(tmp_path, monkeypatch):
    monkeypatch.setattr(_codextokens1227_TP, "HOME", tmp_path)
    home = tmp_path
    st, en = _codextokens1227_NOW - _codextokens1227_dt.timedelta(minutes=5), _codextokens1227_NOW + _codextokens1227_dt.timedelta(minutes=10)
    _codextokens1227_rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-00-abc.jsonl",
             _codextokens1227_meta("/w", "deadbeef"), [_token_count(1000, 300, 50, 400, 60)])
    vals = _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert vals["tok_in_fresh"] == 650 and vals["tokens_in"] == 1000
    assert vals["tok_cache_read"] == 300 and vals["tok_cache_write"] == 50
    assert vals["tok_output"] == 400 and vals["tok_reasoning"] == 60 and vals["tokens_out"] == 400
    assert "usage_note" not in vals
    # a different cwd never matches, even inside the window
    assert _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, cwd="/other")["usage_note"].startswith("no rollout")
    # the head sha alone matches when the cwd is unknown
    same = _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, head="deadbeef")
    assert same["tok_in_fresh"] == 650
    # a rollout outside the window never matches
    far = _codextokens1227_rollout(home, "2026/12/26", "rollout-2026-12-26T10-00-00-abc.jsonl",
                   _codextokens1227_meta("/w", "ffff", ts="2026-12-26T10:00:00Z"), [_token_count(5, 0, 0, 1, 0)])
    assert _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, cwd="/w")["tok_in_fresh"] == 650
    far.unlink()
    # two rollouts in the window for the same cwd are not a certain match
    _codextokens1227_rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-01-abc.jsonl",
             _codextokens1227_meta("/w", "deadbeef", ts="2026-12-27T10:00:30Z"), [_token_count(9, 0, 0, 1, 0)])
    amb = _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert amb["usage_note"].startswith("several rollouts"), amb
    # a matched rollout without token usage says no-data, never zero-looking columns
    p = _codextokens1227_rollout(home, "2026/12/27", "rollout-2026-12-27T11-00-00-abc.jsonl",
                 _codextokens1227_meta("/w2", ts="2026-12-27T11:00:00Z"), [])
    st2, en2 = _codextokens1227_NOW + _codextokens1227_dt.timedelta(hours=1) - _codextokens1227_dt.timedelta(minutes=5), _codextokens1227_NOW + _codextokens1227_dt.timedelta(hours=1, minutes=10)
    nodata = _codextokens1227_TP.codex_job_vals("j2", "codex", st2, en2, cwd="/w2")
    assert nodata == {"usage_note": "no-data: codex rollout exposes no token usage"}, nodata


def test_codex_rollout_meta_parsed_once_per_file(tmp_path, monkeypatch):
    home = tmp_path / "h" / ".codex"
    _codextokens1227_rollout(tmp_path / "h", "2026/12/27", "rollout-a.jsonl", _codextokens1227_meta("/x/work/j1", "sha1"), [])
    real, calls = _codextokens1227_TP.codex_session_meta, []
    monkeypatch.setattr(_codextokens1227_TP, "codex_session_meta", lambda p: (calls.append(p), real(p))[1])
    st, en = _codextokens1227_NOW, _codextokens1227_NOW + _codextokens1227_dt.timedelta(minutes=10)
    for job in ("j1", "j2"):
        assert _codextokens1227_TP.codex_match_rollout(job, "codex", st, en, homes=home)[1] == "ok"
    assert len(calls) == 1


def test_codex_is_out_of_no_usage_tools():
    assert "codex" not in NO_USAGE_TOOLS
    assert _codextokens1227_TP.codex_rollout_usage  # the parser exists


def test_codex_rerun_same_repo_does_not_take_other_session(tmp_path, monkeypatch):
    monkeypatch.setattr(_codextokens1227_TP, "HOME", tmp_path)
    home = tmp_path
    st, en = _codextokens1227_NOW - _codextokens1227_dt.timedelta(minutes=5), _codextokens1227_NOW + _codextokens1227_dt.timedelta(minutes=10)
    _codextokens1227_rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-00-aaa.jsonl",
             _codextokens1227_meta("/repo", "aaa111", ts="2026-12-27T10:00:00Z"), [_token_count(100, 0, 0, 10, 4)])
    _codextokens1227_rollout(home, "2026/12/27", "rollout-2026-12-27T10-05-00-bbb.jsonl",
             _codextokens1227_meta("/repo", "bbb222", ts="2026-12-27T10:05:00Z"), [_token_count(200, 0, 0, 20, 8)])
    a = _codextokens1227_TP.codex_job_vals("j1", "codex", st, en, cwd="/repo", head="aaa111")
    assert a["tokens_in"] == 100 and a["tokens_out"] == 10, a
    b = _codextokens1227_TP.codex_job_vals("j2", "codex", st, en, cwd="/repo", head="bbb222")
    assert b["tokens_in"] == 200 and b["tokens_out"] == 20, b
    assert _codextokens1227_TP.codex_job_vals("j3", "codex", st, en, cwd="/repo", head="ccc333")["usage_note"].startswith("no rollout")


def test_session_meta_stops_at_the_meta_line(tmp_path, monkeypatch):
    """Matching a job reads each rollout's meta for every candidate; a long rollout must not be parsed past its first line."""
    meta = {"type": "session_meta", "payload": {"id": "s1", "timestamp": "2026-12-27T09:00:00Z", "cwd": "/w", "git": {"commit_hash": "abc"}}}
    usage = [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": i}}}} for i in range(5000)]
    p = _codextokens1227_rollout(tmp_path, "2026/12/27", "rollout-long.jsonl", meta, usage)
    parsed = []
    real = _codextokens1227_TP.json.loads
    monkeypatch.setattr(_codextokens1227_TP.json, "loads", lambda s, *a, **k: (parsed.append(1), real(s, *a, **k))[1])
    assert _codextokens1227_TP.codex_session_meta(p)["id"] == "s1"
    assert len(parsed) == 1, len(parsed)

# merged from test_codex_box_rollout_1228.py
"""A codex job that ran on a box never takes a host rollout (ask 1080 recount: another job's tokens matched by base commit)."""
from swarm.core import telemetry_parse as _codexboxrollout1228_TP


def test_a_box_run_takes_no_host_rollout(monkeypatch):
    monkeypatch.setattr(_codexboxrollout1228_TP, "codex_match_rollout", lambda *a, **k: (_ for _ in ()).throw(AssertionError("matched a host rollout")))
    vals = _codexboxrollout1228_TP.codex_job_vals("j", "codex", text="sandbox ssh job1\nwork\ntokens used\n134,917\n")
    assert set(vals) == {"usage_note"} and "box" in vals["usage_note"] and "134917" in vals["usage_note"]


def test_a_host_retry_appended_to_a_box_log_still_matches_on_its_cwd(monkeypatch):
    seen = []
    monkeypatch.setattr(_codexboxrollout1228_TP, "codex_match_rollout", lambda *a, **k: seen.append(k["cwd"]) or (None, "none"))
    _codexboxrollout1228_TP.codex_job_vals("j", "codex", cwd="/w/j", text="sandbox ssh job1\nbox failed\n")
    assert seen == ["/w/j"]
