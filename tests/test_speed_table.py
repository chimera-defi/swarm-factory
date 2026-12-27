"""Tokens/s per provider and model from an opencode-shaped db (SPEED.tsv)."""
import json, pathlib, shutil, sqlite3, tempfile

from swarm.addons import tokens as R
from swarm.core import telemetry_parse


def make_db(path, now_ms):
    con = sqlite3.connect(path)
    con.execute("create table message (id text primary key, session_id text, time_created integer, time_updated integer, data text)")
    H = 3600 * 1000

    def add(i, t, d):
        con.execute("insert into message values (?,?,?,?,?)", (f"m{i}", "s", t, t, json.dumps(d)))

    def asst(out, reas, dur_s, cost, role="assistant"):
        return {"role": role, "providerID": "opencode", "modelID": "deepseek-v4.1-flash", "cost": cost,
                "tokens": {"input": 10, "output": out, "reasoning": reas, "cache": {"read": 0, "write": 0}},
                "time": {"created": 1000, "completed": 1000 + int(dur_s * 1000)}}
    add(1, now_ms - H, asst(100, 0, 2.0, 0.5))          # 50 tok/s
    add(2, now_ms - 2 * H, asst(60, 40, 4.0, 0.25))     # output+reasoning 100 over 4 s = 25 tok/s
    add(3, now_ms - 3 * H, asst(30, 0, 1.0, 0))         # 30 tok/s
    add(4, now_ms - 48 * H, asst(999, 0, 1.0, 9))       # outside the window
    add(5, now_ms - H, asst(50, 0, 1.0, 1, role="user"))  # not an assistant message
    con.commit(); con.close()


def test_summary_and_tsv():
    d = pathlib.Path(tempfile.mkdtemp())
    try:
        now = 1_800_000_000
        make_db(d / "o.db", now * 1000)
        rows = R.summarize(telemetry_parse.messages(d / "o.db", int((now - 24 * 3600) * 1000)))
        assert len(rows) == 1, rows
        r = rows[0]
        assert r["n"] == 3 and r["med_tps"] == 30 and r["p90_tps"] == 50 and r["med_s"] == 2.0, r
        assert r["tokens"] == 260 and abs(r["cost"] - 0.75) < 1e-9, r
        R.write_tsv(d / "o.db", d / "SPEED.tsv", now=now)
        cells = (d / "SPEED.tsv").read_text().splitlines()[1].split("\t")
        assert cells[2:6] == ["opencode", "deepseek-v4.1-flash", "3", "30.00"], cells
    finally:
        shutil.rmtree(d)


def test_no_database_is_said_plainly(tmp_path):
    assert R.run_summary(tmp_path / "none.db", tmp_path / "SPEED.tsv") == f"speed: skipped, no OpenCode database at {tmp_path / 'none.db'}"
