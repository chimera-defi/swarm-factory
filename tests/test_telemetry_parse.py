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
    """ASKS 916: the graceful restart/deploy drain receipts (WIP saved, requeue or -cont) are by design, not failures."""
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
