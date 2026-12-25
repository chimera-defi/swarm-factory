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
    assert P.classify("fail priv-report-in-diff", "branch reset to base", "no such file", "j") == ("priv_report_in_diff", "swarm")
    assert P.classify("fail rc=1", "no-change", "grep STATUS.tsv: fail key-in-diff", "j") != ("key_in_diff", "swarm")
    # causes.auth accepts "authentication failed"; telemetry's wording never did, so its result is kept.
    assert P.classify("fail rc=1", "", "authentication failed", "j") == ("crash", "swarm")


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
