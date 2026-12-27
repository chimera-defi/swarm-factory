"""fx-codex-tokens: codex job tokens from its rollout files (fake homes only, no network)."""
import datetime as dt, json, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from swarm.core import telemetry_parse as TP
from swarm.core.telemetry_schema import NO_USAGE_TOOLS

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


def _token_count(inp, cached, cw, out, reason):
    u = {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": cw,
         "output_tokens": out, "reasoning_output_tokens": reason, "total_tokens": inp + out + reason}
    return {"timestamp": "2026-12-27T10:05:00Z", "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": u}}}


def test_codex_rollout_tokens_ingest_and_matching(tmp_path, monkeypatch):
    monkeypatch.setattr(TP, "HOME", tmp_path)
    home = tmp_path
    st, en = NOW - dt.timedelta(minutes=5), NOW + dt.timedelta(minutes=10)
    _rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-00-abc.jsonl",
             _meta("/w", "deadbeef"), [_token_count(1000, 300, 50, 400, 60)])
    vals = TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert vals["tok_in_fresh"] == 650 and vals["tokens_in"] == 1000
    assert vals["tok_cache_read"] == 300 and vals["tok_cache_write"] == 50
    assert vals["tok_output"] == 400 and vals["tok_reasoning"] == 60 and vals["tokens_out"] == 400
    assert "usage_note" not in vals
    # a different cwd never matches, even inside the window
    assert TP.codex_job_vals("j1", "codex", st, en, cwd="/other")["usage_note"].startswith("no rollout")
    # the head sha alone matches when the cwd is unknown
    same = TP.codex_job_vals("j1", "codex", st, en, head="deadbeef")
    assert same["tok_in_fresh"] == 650
    # a rollout outside the window never matches
    far = _rollout(home, "2026/12/26", "rollout-2026-12-26T10-00-00-abc.jsonl",
                   _meta("/w", "ffff", ts="2026-12-26T10:00:00Z"), [_token_count(5, 0, 0, 1, 0)])
    assert TP.codex_job_vals("j1", "codex", st, en, cwd="/w")["tok_in_fresh"] == 650
    far.unlink()
    # two rollouts in the window for the same cwd are not a certain match
    _rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-01-abc.jsonl",
             _meta("/w", "deadbeef", ts="2026-12-27T10:00:30Z"), [_token_count(9, 0, 0, 1, 0)])
    amb = TP.codex_job_vals("j1", "codex", st, en, cwd="/w")
    assert amb["usage_note"].startswith("several rollouts"), amb
    # a matched rollout without token usage says no-data, never zero-looking columns
    p = _rollout(home, "2026/12/27", "rollout-2026-12-27T11-00-00-abc.jsonl",
                 _meta("/w2", ts="2026-12-27T11:00:00Z"), [])
    st2, en2 = NOW + dt.timedelta(hours=1) - dt.timedelta(minutes=5), NOW + dt.timedelta(hours=1, minutes=10)
    nodata = TP.codex_job_vals("j2", "codex", st2, en2, cwd="/w2")
    assert nodata == {"usage_note": "no-data: codex rollout exposes no token usage"}, nodata


def test_codex_rollout_meta_parsed_once_per_file(tmp_path, monkeypatch):
    home = tmp_path / "h" / ".codex"
    _rollout(tmp_path / "h", "2026/12/27", "rollout-a.jsonl", _meta("/x/work/j1", "sha1"), [])
    real, calls = TP.codex_session_meta, []
    monkeypatch.setattr(TP, "codex_session_meta", lambda p: (calls.append(p), real(p))[1])
    st, en = NOW, NOW + dt.timedelta(minutes=10)
    for job in ("j1", "j2"):
        assert TP.codex_match_rollout(job, "codex", st, en, homes=home)[1] == "ok"
    assert len(calls) == 1


def test_codex_is_out_of_no_usage_tools():
    assert "codex" not in NO_USAGE_TOOLS
    assert TP.codex_rollout_usage  # the parser exists


def test_codex_rerun_same_repo_does_not_take_other_session(tmp_path, monkeypatch):
    monkeypatch.setattr(TP, "HOME", tmp_path)
    home = tmp_path
    st, en = NOW - dt.timedelta(minutes=5), NOW + dt.timedelta(minutes=10)
    _rollout(home, "2026/12/27", "rollout-2026-12-27T10-00-00-aaa.jsonl",
             _meta("/repo", "aaa111", ts="2026-12-27T10:00:00Z"), [_token_count(100, 0, 0, 10, 4)])
    _rollout(home, "2026/12/27", "rollout-2026-12-27T10-05-00-bbb.jsonl",
             _meta("/repo", "bbb222", ts="2026-12-27T10:05:00Z"), [_token_count(200, 0, 0, 20, 8)])
    a = TP.codex_job_vals("j1", "codex", st, en, cwd="/repo", head="aaa111")
    assert a["tokens_in"] == 100 and a["tokens_out"] == 10, a
    b = TP.codex_job_vals("j2", "codex", st, en, cwd="/repo", head="bbb222")
    assert b["tokens_in"] == 200 and b["tokens_out"] == 20, b
    assert TP.codex_job_vals("j3", "codex", st, en, cwd="/repo", head="ccc333")["usage_note"].startswith("no rollout")


def test_session_meta_stops_at_the_meta_line(tmp_path, monkeypatch):
    """Matching a job reads each rollout's meta for every candidate; a long rollout must not be parsed past its first line."""
    meta = {"type": "session_meta", "payload": {"id": "s1", "timestamp": "2026-12-27T09:00:00Z", "cwd": "/w", "git": {"commit_hash": "abc"}}}
    usage = [{"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": i}}}} for i in range(5000)]
    p = _rollout(tmp_path, "2026/12/27", "rollout-long.jsonl", meta, usage)
    parsed = []
    real = TP.json.loads
    monkeypatch.setattr(TP.json, "loads", lambda s, *a, **k: (parsed.append(1), real(s, *a, **k))[1])
    assert TP.codex_session_meta(p)["id"] == "s1"
    assert len(parsed) == 1, len(parsed)
