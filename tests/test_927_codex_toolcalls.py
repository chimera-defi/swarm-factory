"""ASKS 927 follow-up: tool_calls from the codex rollout that already matches the job (fake homes only, no network)."""
import datetime as dt, json, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from swarm.core import telemetry_parse as TP

NOW = dt.datetime(2026, 12, 27, 10, 0, tzinfo=dt.timezone.utc)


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
    st, en = NOW - dt.timedelta(minutes=5), NOW + dt.timedelta(minutes=10)
    _rollout(tmp_path, "2026/12/27", "rollout-2026-12-27T10-00-00-abc.jsonl", _meta("/w", "deadbeef"),
             [_item("custom_tool_call"), _item("custom_tool_call_output"), _item("message"), _item("function_call")])
    vals = TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert vals["tool_calls"] == 2, vals
    # an empty rollout carries no response item: no count, never a zero
    _rollout(tmp_path, "2026/12/27", "rollout-2026-12-27T11-00-00-abc.jsonl", _meta("/w2", ts="2026-12-27T11:00:00Z"), [])
    st2, en2 = NOW + dt.timedelta(hours=1) - dt.timedelta(minutes=5), NOW + dt.timedelta(hours=1, minutes=10)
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
