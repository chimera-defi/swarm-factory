# merged from test_telemetry_usage_1228.py
"""Devin transcript usage, box first-edit stamps and codex total-only logs (ASKS trace usage)."""
import datetime as dt
import json
import pathlib
import sqlite3
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import telemetry_parse as P

UTC = dt.timezone.utc


def _devin_store(tmp_path, monkeypatch, job="bf-1228-a", created=1700000000, metrics=None, steps=None, workdir=None):
    cli = tmp_path / ".local" / "share" / "devin" / "cli"
    (cli / "transcripts").mkdir(parents=True)
    con = sqlite3.connect(cli / "sessions.db")
    con.execute("CREATE TABLE sessions (id TEXT, working_directory TEXT, created_at INTEGER)")
    con.execute("INSERT INTO sessions VALUES ('s1', ?, ?)", (str(workdir or tmp_path / "work" / job), created))
    con.commit(); con.close()
    (cli / "transcripts" / "s1.json").write_text(json.dumps({"session_id": "s1", "steps": steps or [], "final_metrics": metrics or {}}))
    monkeypatch.setattr(P, "HOME", tmp_path)
    return cli


def test_devin_final_metrics_become_token_columns(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch, metrics={"total_prompt_tokens": 1000, "total_completion_tokens": 40, "total_cached_tokens": 700})
    st = dt.datetime.fromtimestamp(1700000000, UTC); en = st + dt.timedelta(minutes=30)
    assert P.devin_job_vals("bf-1228-a", "devin", st, en) == {
        "tokens_in": 1000, "tokens_out": 40, "tok_output": 40,
        "tok_in_fresh": 300, "tok_cache_read": 700, "tok_cache_write": None}


def test_devin_without_final_metrics_sums_step_metrics(tmp_path, monkeypatch):
    steps = [{"metrics": {"prompt_tokens": 100, "completion_tokens": 5, "cached_tokens": 80,
                          "extra": {"cache_creation_input_tokens": 10}}},
             {"metrics": {"prompt_tokens": 50, "completion_tokens": 6, "cached_tokens": 20},
              "tool_calls": [{"function_name": "exec"}]}]
    _devin_store(tmp_path, monkeypatch, steps=steps)
    st = dt.datetime.fromtimestamp(1700000000, UTC)
    vals = P.devin_job_vals("bf-1228-a", "devinhaiku", st, st + dt.timedelta(minutes=30))
    assert (vals["tokens_in"], vals["tokens_out"], vals["tok_cache_read"], vals["tok_cache_write"]) == (150, 11, 100, 10)
    assert vals["tok_in_fresh"] == 40 and vals["tool_calls"] == 1


def test_devin_job_without_a_transcript_says_so(tmp_path, monkeypatch):
    _devin_store(tmp_path, monkeypatch, job="other")
    st = dt.datetime.fromtimestamp(1700000000, UTC)
    vals = P.devin_job_vals("bf-1228-a", "devin", st, st + dt.timedelta(minutes=30))
    assert "tokens_in" not in vals and vals["usage_note"].startswith("no-data: no Devin session transcript")


def test_box_session_export_stamps_the_first_write_or_edit(tmp_path):
    (tmp_path / "out").mkdir()
    session = {"messages": [{"parts": [
        {"type": "tool", "tool": "bash", "state": {"time": {"start": 1700000010000}}},
        {"type": "tool", "tool": "read", "state": {"time": {"start": 1700000020000}}},
        {"type": "tool", "tool": "edit", "state": {"time": {"start": 1700000030000}}},
        {"type": "tool", "tool": "write", "state": {"time": {"start": 1700000040000}}}]}]}
    (tmp_path / "out" / "bf-1228-b.fw.session.json").write_text(json.dumps(session))
    st = dt.datetime.fromtimestamp(1700000000, UTC)
    assert P.session_edit_ts("bf-1228-b", "fw", st, st + dt.timedelta(minutes=30), root=tmp_path) == "2023-11-14T22:13Z"


def test_box_session_export_with_no_write_has_no_edit_stamp(tmp_path):
    (tmp_path / "out").mkdir()
    session = {"messages": [{"parts": [{"type": "tool", "tool": "bash", "state": {"time": {"start": 1700000010000}}}]}]}
    (tmp_path / "out" / "rv-1228-c.fw.session.json").write_text(json.dumps(session))
    st = dt.datetime.fromtimestamp(1700000000, UTC)
    assert P.session_edit_ts("rv-1228-c", "fw", st, st + dt.timedelta(minutes=30), root=tmp_path) is None


def test_codex_log_total_is_a_note_never_a_split(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "codex_match_rollout", lambda *a, **k: (None, "none"))
    vals = P.codex_job_vals("rv-1228-d", "codex", text="...\ntokens used\n59,825\n")
    assert vals == {"usage_note": "no rollout file matched this codex job; log reports 59825 total tokens, no input/output split"}
    assert P.codex_log_total("no token line") is None
