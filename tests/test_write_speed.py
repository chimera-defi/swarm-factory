# merged from test_write_speed_1198.py
"""Write speed and time to first token (ASKS 1198): per message from opencode parts, the box closing line and its script (fakes only, no network)."""
import json, pathlib, re, sqlite3, sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from swarm.boxes import agent37
from swarm.core import telemetry_parse as tp
from swarm.core import telemetry_ingest as ti


def _oc_db(path):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE session (id TEXT, time_created INTEGER, model TEXT, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER);
        CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
    """)
    con.execute("INSERT INTO session VALUES ('s', 0, '{\"providerID\":\"fw\",\"id\":\"x\"}', 10, 50, 10, 0, 0)")
    msgs = [   # id, created, completed, output, reasoning
        ("m1", 1000, 4000, 40, 0),
        ("m2", 5000, 9000, 60, 0),   # has a tool part: left out of write speed
        ("m3", 10000, 12000, 10, 10),
    ]
    for mid, c, d, out, reason in msgs:
        data = {"role": "assistant", "providerID": "fw", "modelID": "x", "time": {"created": c, "completed": d}, "tokens": {"output": out, "reasoning": reason, "input": 5, "cache": {"read": 0, "write": 0}}}
        con.execute("INSERT INTO message VALUES (?, 's', ?, ?)", (mid, c, json.dumps(data)))
    parts = [   # message, type, start, end (tool parts carry state.time)
        ("m1", "text", 1500, 3500),
        ("m2", "text", 5200, 6200), ("m2", "tool", 6200, 8000),
        ("m3", "reasoning", 10500, 11500), ("m3", "text", 11400, 11900),
    ]
    for i, (mid, typ, a, b) in enumerate(parts):
        d = {"type": typ, "state": {"time": {"start": a, "end": b}}} if typ == "tool" else {"type": typ, "time": {"start": a, "end": b}}
        con.execute("INSERT INTO part VALUES (?, ?, 's', ?, ?)", (f"p{i}", mid, a, json.dumps(d)))
    con.commit(); con.close()


def test_write_stats_counts_only_messages_without_tool_calls(tmp_path):
    db = tmp_path / "oc.db"; _oc_db(db)
    ms = [m for _p, _m, m in tp.messages(str(db), 0)]
    by = {m["t"]: m for m in ms}
    assert by[1000]["tooled"] is False and by[5000]["tooled"] is True and by[10000]["tooled"] is False
    assert by[1000]["write"] == 2.0 and by[1000]["ttft"] == 0.5
    assert by[10000]["write"] == 1.4   # reasoning 10.5-11.5 and text 11.4-11.9 overlap: union is 1.4 s
    assert tp.write_stats(ms) == (17.65, 0.5)   # (40 + 20) tokens over 3.4 s; median ttft of two messages


def test_box_script_writes_the_same_fields_and_the_line_parses(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    db = tmp_path / ".local/share/opencode/opencode.db"; db.parent.mkdir(parents=True)
    _oc_db(db)
    monkeypatch.setattr(sys, "argv", ["box", "0"])
    exec(agent37.BOX_TOKENS, {})
    line = capsys.readouterr().out.strip().splitlines()[-1]
    m = tp.BOX_TOKENS_RE.search(line)
    assert m and m.group(13, 14, 15) == ("3400", "60", "500") and m.group(12) == "1"
    vals = ti.box_vals({"in": 10, "cache": 0, "cr": 0, "cw": 0, "reason": 10, "out": 50, "model": "fw/x", "variant": "high",
                        "gen_ms": 3000, "gen_tok": 50, "write_ms": 3400, "write_tok": 60, "ttft_ms": 500}, None)
    assert vals["write_tps"] == round(60 * 1000 / 3400, 2) and vals["ttft_s"] == 0.5


def test_old_box_line_without_write_fields_still_parses():
    old = "box-tokens in=100 out=20 cache=5 cr=4 cw=1 reason=3 model=fireworks/x variant=high gen_ms=400 gen_tok=20 t0=1700000000 tool_calls=2"
    m = tp.BOX_TOKENS_RE.search(old)
    assert m and m.group(12) == "2" and m.group(13) is None and m.group(14) is None and m.group(15) is None
    vals = ti.box_vals({"in": 1, "cache": 0, "cr": 0, "cw": 0, "reason": 0, "out": 20, "model": "fw/x", "variant": "high", "gen_ms": 400, "gen_tok": 20,
                        "write_ms": None, "write_tok": None, "ttft_ms": None}, None)
    assert vals["write_tps"] is None and vals["ttft_s"] is None
