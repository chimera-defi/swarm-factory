"""A codex job that ran on a box never takes a host rollout (ask 1080 recount: another job's tokens matched by base commit)."""
from swarm.core import telemetry_parse as TP


def test_a_box_run_takes_no_host_rollout(monkeypatch):
    monkeypatch.setattr(TP, "codex_match_rollout", lambda *a, **k: (_ for _ in ()).throw(AssertionError("matched a host rollout")))
    vals = TP.codex_job_vals("j", "codex", text="sandbox ssh job1\nwork\ntokens used\n134,917\n")
    assert set(vals) == {"usage_note"} and "box" in vals["usage_note"] and "134917" in vals["usage_note"]


def test_a_host_retry_appended_to_a_box_log_still_matches_on_its_cwd(monkeypatch):
    seen = []
    monkeypatch.setattr(TP, "codex_match_rollout", lambda *a, **k: seen.append(k["cwd"]) or (None, "none"))
    TP.codex_job_vals("j", "codex", cwd="/w/j", text="sandbox ssh job1\nbox failed\n")
    assert seen == ["/w/j"]
