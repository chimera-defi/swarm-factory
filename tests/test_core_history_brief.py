"""core.history (canonical STATUS.tsv) and core.brief (canonical brief parser).

Run: python3 -m pytest tests/test_core_history_brief.py -q
"""
import os
import pathlib
import sys
import threading
import time

import pytest

from conftest import lane, mkrepo

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core import brief as B  # noqa: E402
from swarm.core import history as H  # noqa: E402


# ---------------------------------------------------------------- history ----

def test_parse_line_shapes():
    # exact trailing ISO stamp wins over the legacy leading clock and is dropped from detail
    r = H.parse_line("12:00Z\tlane-a\tjob-1\tok\tdone\t2026-12-23T12:00:00Z")
    assert (r.ts, r.lane, r.job_id, r.status, r.detail) == (
        "2026-12-23T12:00:00Z", "lane-a", "job-1", "ok", "done")
    # no trailing stamp: the leading clock is the timestamp
    r = H.parse_line("12:00Z\tlane-a\tjob-1\tstart")
    assert (r.ts, r.lane, r.job_id, r.status, r.detail) == ("12:00Z", "lane-a", "job-1", "start", "")
    # epoch trailing stamp
    r = H.parse_line("12:00Z\tlane-a\tjob-1\tok\tx\t1700000000")
    assert r.ts == "1700000000" and r.detail == "x"
    # ISO first cell, no trailing stamp
    r = H.parse_line("2026-12-23T12:00:00Z\tlane-a\tjob-1\tok")
    assert r.ts == "2026-12-23T12:00:00Z"
    # tabs inside a detail message are preserved, never shifted into a column
    r = H.parse_line("12:00Z\tlane-a\tjob-1\tok\tpart one\tpart two")
    assert (r.lane, r.job_id, r.status, r.detail) == ("lane-a", "job-1", "ok", "part one\tpart two")
    # a job id of '-' (host rows) parses
    r = H.parse_line("12:00Z\thost\t-\tstart hold: high load\tload 9")
    assert (r.lane, r.job_id, r.status) == ("host", "-", "start hold: high load")
    # a raw copy is kept
    assert H.parse_line("12:00Z\tlane-a\tjob-1\tok").raw == "12:00Z\tlane-a\tjob-1\tok"


@pytest.mark.parametrize("line", ["", "   ", "12:00Z", "12:00Z\tlane-a", "12:00Z\tlane-a\tjob-1"])
def test_parse_line_truncated_is_none(line):
    assert H.parse_line(line) is None


def test_rows_cache_and_invalidation(tmp_path, monkeypatch):
    p = tmp_path / "STATUS.tsv"
    p.write_text("12:00Z\tlane-a\tjob-1\tok\tdone\n12:01Z\tlane-a\tjob-2\tfail\tboom\n")
    calls = {"n": 0}
    real = H.parse_line

    def counting(line):
        calls["n"] += 1
        return real(line)

    monkeypatch.setattr(H, "parse_line", counting)
    H._CACHE.clear()
    H._LINES.clear()
    first = H.rows(p)
    assert [r.job_id for r in first] == ["job-1", "job-2"] and calls["n"] == 2
    # unchanged file: served from cache, no reparse
    again = H.rows(p)
    assert calls["n"] == 2 and [r.job_id for r in again] == ["job-1", "job-2"]
    # an append changes (mtime_ns, size): the file is read again, and only the new line is parsed
    H.append(p, "12:02Z", "job-3", "lane-a", "ok", "done")
    third = H.rows(p)
    assert calls["n"] == 3 and [r.job_id for r in third] == ["job-1", "job-2", "job-3"]


def test_rows_since_keeps_undated_rows(tmp_path):
    p = tmp_path / "STATUS.tsv"
    p.write_text("12:00Z\tl\told\tok\tlegacy\n"
                 "2026-12-23T12:00:00Z\tl\tnew\tok\trecent\n"
                 "2020-01-01T00:00:00Z\tl\tancient\tok\treally old\n")
    H._CACHE.clear()
    got = {r.job_id for r in H.rows(p, since="2026-01-01T00:00:00Z")}
    assert got == {"old", "new"}  # legacy undated kept, ancient dropped


def test_last_and_latest_by_id(tmp_path):
    p = tmp_path / "STATUS.tsv"
    p.write_text("12:00Z\tl\tjob-1\tstart\n"
                 "12:01Z\tl\tjob-2\tstart\n"
                 "12:02Z\tl\tjob-1\tok\tdone\n")
    H._CACHE.clear()
    latest = H.latest_by_id(p)
    assert set(latest) == {"job-1", "job-2"} and latest["job-1"].status == "ok"


def test_append_sanitizes_and_roundtrips(tmp_path):
    p = tmp_path / "STATUS.tsv"
    line = H.append(p, "12:00Z", "job-9", "lane-b", "ok", "a\tb\nc\rd")
    assert "\n" not in line and "\r" not in line
    r = H.rows(p)[-1]
    assert (r.ts, r.lane, r.job_id, r.status, r.detail) == ("12:00Z", "lane-b", "job-9", "ok", "a b c d")
    # the row occupies exactly one physical line with the expected column count
    raw = p.read_text().splitlines()
    assert len(raw) == 1 and raw[0].count("\t") == 4


def test_append_is_atomic_under_threads(tmp_path):
    p = tmp_path / "STATUS.tsv"
    n = 8

    def worker(k):
        for i in range(25):
            H.append(p, "12:00Z", f"job-{k}-{i}", "lane", "start", "x\ty")

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    H._CACHE.clear()
    got = H.rows(p)
    assert len(got) == n * 25
    assert all(r.detail == "x y" and r.lane == "lane" for r in got)


@pytest.mark.parametrize("status,want", [
    ("ok", "ok"), ("reviewed", "reviewed"), ("start", "start"), ("stuck", "stuck"),
    ("dropped", "dropped"), ("dropped_on_restart", "dropped"),
    ("requeued", "requeued"), ("stopped", "requeued"), ("oom", "requeued"),
    ("fail", "fail"), ("fail key-in-diff", "fail"), ("noop", "fail"), ("no_work", "fail"),
    ("held", "other"), ("quota", "other"), ("skipped", "other"), ("bad brief", "other"),
])
def test_outcome_normalizes(status, want):
    assert H.outcome(H.Row(status=status)) == want


# ------------------------------------------------------------------ brief ----

GOOD = "cwd: /tmp\nlane: any\ntimeout: 3600\ntier: 0\nFix the thing and run the narrow test.\n"


def test_parse_recognizes_timeout_and_headers():
    b = B.parse(GOOD)
    assert b.headers["cwd"] == "/tmp" and b.headers["lane"] == "any"
    assert b.headers["timeout"] == "3600" and b.headers["tier"] == "0"
    assert b.body == "Fix the thing and run the narrow test.\n"
    assert b.raw == GOOD


def test_timeout_is_a_known_key():
    assert "timeout" in B.KEYS


def test_parse_render_roundtrip():
    for text in (GOOD,
                 "cwd: /tmp\nlane: any\n\nbody after a blank line\n",
                 "cwd: /tmp\nlane: any\n",
                 "no header at all, just text\n"):
        assert B.render(B.parse(text)) == text


def test_problems_valid_brief(tmp_path):
    text = f"cwd: {tmp_path}\nlane: any\ntimeout: 120\nDo the work and run the narrow check.\n"
    assert B.problems(text) == []


def test_problems_missing_cwd_and_lane():
    errs = B.problems("just some text\nmore text\nand more text here\n", check_cwd=False)
    joined = "\n".join(errs)
    assert "first line must be cwd" in joined and "second line must be lane" in joined


def test_problems_short_brief():
    assert any(B.FEWER_LINES in e for e in B.problems("hello\n", check_cwd=False))


def test_problems_relative_priv_reports():
    text = "cwd: /tmp\nlane: any\nWrite the report to priv_reports/LOOK.md and finish.\n"
    errs = B.problems(text, check_cwd=False)
    want = str(B.PRIV_REPORT / "LOOK.md")
    assert any("priv_reports/LOOK.md" in e and "is relative" in e and want in e for e in errs), errs


def test_problems_cwd_not_a_directory_is_gated_by_check_cwd(tmp_path):
    missing = str(tmp_path / "does-not-exist")
    text = f"cwd: {missing}\nlane: any\nDo the work and run the narrow check.\n"
    assert any(B.CWD_NOT_DIR in e for e in B.problems(text, check_cwd=True))
    assert not any(B.CWD_NOT_DIR in e for e in B.problems(text, check_cwd=False))


def test_problems_option_values():
    base = "cwd: /tmp\nlane: any\nDo the work and run the narrow check.\n"
    assert any("where must be" in e for e in B.problems(base.replace("lane: any", "lane: any\nwhere: cloud"), check_cwd=False))
    assert any("parallel must be" in e for e in B.problems(base.replace("lane: any", "lane: any\nparallel: maybe"), check_cwd=False))
    assert any("review must be" in e for e in B.problems(base.replace("lane: any", "lane: any\nreview: yes"), check_cwd=False))


def test_repair_orders_and_defaults(tmp_path):
    # lane before cwd is reordered; a missing lane is added
    text, notes = B.repair("lane: any\ncwd: /tmp\nDo the work and run the narrow check.\n")
    assert text.startswith("cwd: /tmp\nlane: any\n") and notes
    text2, notes2 = B.repair("cwd: /tmp\nDo the work and run the narrow check.\n")
    assert text2.startswith("cwd: /tmp\nlane: any\n") and notes2


def test_repair_normalizes_bom_and_crlf():
    text, notes = B.repair("\ufeffcwd: /tmp\r\nlane: any\r\nDo the work and run the narrow check.\n")
    assert text == "cwd: /tmp\nlane: any\nDo the work and run the narrow check.\n"
    assert any("BOM" in n for n in notes) and any("line endings" in n for n in notes)


def test_repair_makes_a_relative_cwd_absolute(tmp_path):
    rel = os.path.relpath(tmp_path, os.getcwd())
    text, notes = B.repair(f"cwd: {rel}\nlane: any\nDo the work and run the narrow check.\n")
    assert text.startswith(f"cwd: {os.path.abspath(rel)}\n") and notes


def test_repair_noop_returns_input_unchanged():
    text = "cwd: /tmp\nlane: any\nDo the work and run the narrow check.\n"
    out, notes = B.repair(text)
    assert out == text and notes == []


def test_take_frontmatter_and_parked_bad_briefs(swarm_stack, monkeypatch, tmp_path):
    st = swarm_stack({"deepseek": lane()})
    T, run = st.root, st.load("run")
    monkeypatch.setattr(run, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(run._offload, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo-b")

    def put(name, text):
        f = T / "queue" / f"{name}.md"
        f.write_text(text)
        os.utime(f, (time.time() - 60,) * 2)

    put("fm-repo", f"---\ntier: 0\nlane: any\n---\nRepo {repo}. Worktree off main.\nDo it.\n")
    t = run.take("deepseek")
    assert t and t["id"] == "fm-repo" and t["cwd"] == str(repo) and t["opts"] == {"tier": "0"}, t
    assert t["brief"].startswith("Repo ") and t["file"].read_text().startswith(f"cwd: {repo}\nlane: any\ntier: 0\nRepo "), t["file"].read_text()
    run.running.clear()

    put("fm-cwd", f"---\ncwd: {repo}\n---\n\nDo the other thing.\n")
    t = run.take("deepseek")
    assert t and t["id"] == "fm-cwd" and t["cwd"] == str(repo) and t["brief"] == "Do the other thing.\n", t
    run.running.clear()

    put("fm-quoted", f'\ufeff\n---\ncwd: "{repo}"\nlane: "any"  # note\n---\n\n    indented first line\n')
    t = run.take("deepseek")
    assert t and t["cwd"] == str(repo) and t["brief"] == "    indented first line\n", t
    run.running.clear()

    bad = {"no-header": "just text\nmore\nand more\n", "short": "hello\n", "no-cwd": "---\nlane: any\n---\nDo it.\n",
           "open": "---\nlane: any\nDo it.\n", "gone": "cwd: /nonexistent-x\nlane: any\nDo it.\n"}
    for n, text in bad.items():
        put(n, text)
    assert run.take("deepseek") is None
    assert [f.stem for f in (T / "done").iterdir()] == [] and not list((T / "queue").iterdir())
    assert sorted(f.stem for f in (T / "queue-parked").iterdir()) == sorted(bad)
    rows = {c[2]: c[4] for c in (l.split("\t") for l in (T / "STATUS.tsv").read_text().splitlines()) if c[3] == "bad brief"}
    assert set(rows) == set(bad) and all(rows.values()), rows
    assert "closing ---" in rows["open"] and "Repo <path>" in rows["no-cwd"] and "nonexistent-x" in rows["gone"] and "3 lines" in rows["short"], rows
    put("gone", bad["gone"]); run.take("deepseek")   # a second bad brief of the same name keeps the first
    assert len(list((T / "queue-parked").glob("gone*.md"))) == 2


def test_original_brief_unwraps_cont_chain(swarm_stack):
    run = swarm_stack({"deepseek": lane()}).load("run")
    base = "Fix x.\nREPORT: sha"
    w1 = "Continue a: your worktree already holds the commits.\nOriginal brief:\n" + base + "\n"
    w2 = "Continue a-cont: your worktree already holds the commits.\nOriginal brief:\n" + w1 + "\n"
    assert run.original_brief(base) == base + "\n"
    assert run.original_brief(w1) == base + "\n" and run.original_brief(w2) == base + "\n"


def test_prompt_wrap_override_and_no_double_inject(swarm_stack, tmp_path, monkeypatch):
    import json
    from swarm.core import prompt as P
    swarm_stack({"free": lane()})
    frames = tmp_path / "frames.json"
    frames.write_text(json.dumps({
        "enabled": True,
        "eval_gate": False,
        "frames": {
            "build": {"name": "build-v1", "head": "HEAD-B", "tail": "TAIL-B"},
            "alt": {"name": "alt-v1", "head": "HEAD-A", "tail": "TAIL-A"},
        },
    }))
    monkeypatch.setattr(P, "PATH", frames)
    applied = P.apply("Fix foo.", "build")
    assert applied.startswith("HEAD-B\n\nFix foo.") and applied.rstrip().endswith("TAIL-B")
    assert P.apply(applied, "build") == applied, "apply must not double-inject"
    wrapped, name = P.wrap("t1", "Fix foo.", "build", "free")
    assert name == "build-v1" and wrapped == applied
    assert P.wrap("t1", wrapped, "build", "free") == (wrapped, None), "wrap must not double-inject"
    assert P.wrap("t1", "Fix foo.", "build", "free", opts={"frame": "none"}) == ("Fix foo.", None)
    alt_text, alt_name = P.wrap("t1", "Fix foo.", "build", "free", opts={"frame": "alt"})
    assert alt_name == "alt-v1" and "HEAD-A" in alt_text and "TAIL-A" in alt_text


def test_max_brief_cap_and_lint_brief_rejections(swarm_stack, tmp_path, capsys):
    import argparse
    from swarm import cli as swarm_cli
    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    ok = f"cwd: {repo}\nlane: any\nEdit a.py and run the narrow test.\n"
    assert B.MAX_BRIEF == 64 * 1024
    below = ok + "x" * (B.MAX_BRIEF - len(ok.encode()) - 1)
    above = ok + "x" * (B.MAX_BRIEF + 1 - len(ok.encode()))
    assert B.problems(below) == []
    assert any(f"cap {B.MAX_BRIEF}" in e for e in B.problems(above))

    good_f = tmp_path / "good-brief.md"
    good_f.write_text(below)
    sw.cmd_lint(argparse.Namespace(file=str(good_f)))
    assert "ok good-brief.md" in capsys.readouterr().out

    big_f = tmp_path / "too-big.md"
    big_f.write_text(above)
    with pytest.raises(SystemExit) as e:
        sw.cmd_lint(argparse.Namespace(file=str(big_f)))
    assert f"cap {B.MAX_BRIEF}" in str(e.value)

    for stem in ("-bad", "bad--id", "ok"):
        bad_f = tmp_path / f"{stem}.md"
        bad_f.write_text(ok)
        with pytest.raises(SystemExit) as e:
            sw.cmd_lint(argparse.Namespace(file=str(bad_f)))
        assert "bad id" in str(e.value)

    (st.root / "queue" / "one.md").write_text(f"cwd: {repo}\nlane: any\npaths: a.py\nEdit a.py and test.\n")
    ov_f = tmp_path / "two-brief.md"
    ov_f.write_text(f"cwd: {repo}\nlane: any\nparallel: yes\nEdit a.py too and run the test.\n")
    sw.cmd_lint(argparse.Namespace(file=str(ov_f)))
    assert "overlaps queued brief one on a.py" in capsys.readouterr().out
    assert sw.overlap_warnings(f"cwd: {repo}\nlane: any\nEdit b.py.\n", "three", st.root) == []


def test_add_rejects_unknown_lane_and_queues_valid(swarm_stack, tmp_path, capsys):
    import argparse
    from swarm import cli as swarm_cli
    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    ns = lambda f, tid: argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                                           run=None, model=None, by=None, replace=None)
    bad = tmp_path / "bad-lane.md"
    bad.write_text(f"cwd: {repo}\nlane: nosuch\nEdit a.py and run the narrow test.\n")
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(ns(bad, "bad-lane"))
    assert "lane 'nosuch' unknown" in str(e.value)
    assert not (st.root / "queue" / "bad-lane.md").exists()
    good = tmp_path / "good-lane.md"
    good.write_text(f"cwd: {repo}\nlane: free\nEdit a.py and run the narrow test.\n")
    sw.cmd_add(ns(good, "good-lane"))
    assert (st.root / "queue" / "good-lane.md").exists()


def test_add_priority_flag_sets_or_replaces_the_header(swarm_stack, tmp_path, capsys):
    import argparse
    from swarm import cli as swarm_cli
    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"
    repo.mkdir()
    ns = lambda **kw: argparse.Namespace(**{"file": None, "id": None, "repo": None, "task": None, "lane": None,
                                            "where": None, "run": None, "model": None, "by": None, "replace": None,
                                            "priority": None, **kw})
    f = tmp_path / "p1.md"
    f.write_text(f"cwd: {repo}\nlane: free\npri: 2\nEdit a.py and run the narrow test.\n")
    sw.cmd_add(ns(file=str(f), id="pri1", priority=9))
    text = (st.root / "queue" / "pri1.md").read_text()
    assert B.parse_headers(text)[0].get("priority") == "9" and "\npri:" not in text
    sw.cmd_add(ns(repo=str(repo), lane="free", task="Edit b.py and run the narrow test.", id="pri2", priority=7))
    assert B.parse_headers((st.root / "queue" / "pri2.md").read_text())[0].get("priority") == "7"
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(ns(file=str(f), id="pri3", priority="high"))
    assert "--priority must be an integer" in str(e.value)
    assert not (st.root / "queue" / "pri3.md").exists()


def test_add_notify_flag_sets_who_is_woken(swarm_stack, tmp_path, capsys):
    import argparse
    from swarm import cli as swarm_cli
    from swarm.core import notify
    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"; repo.mkdir()
    ns = lambda **kw: argparse.Namespace(**{"file": None, "id": None, "repo": None, "task": None, "lane": None,
                                            "where": None, "run": None, "model": None, "by": None, "notify": None,
                                            "replace": None, "priority": None, **kw})
    f = tmp_path / "n1.md"
    f.write_text(f"cwd: {repo}\nlane: free\nby: caller\nEdit a.py and run the narrow test.\n")
    sw.cmd_add(ns(file=str(f), id="note-1", notify="new-desk"))
    text = (st.root / "queue" / "note-1.md").read_text()
    h = B.parse_headers(text)[0]
    assert h.get("notify") == "new-desk" and h.get("by") == "caller"
    assert notify.asker(text) == "new-desk"
    assert notify.asker_of("note-1", "note-1", text=text) == "new-desk"
    bad = tmp_path / "n2.md"; bad.write_text(f"cwd: {repo}\nlane: free\nEdit b.py and run the narrow test.\n")
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(ns(file=str(bad), id="note-2", notify="has space"))
    assert "--notify" in str(e.value) and not (st.root / "queue" / "note-2.md").exists()


def test_brief_bounces_posts_once_per_brief(tmp_path):
    import sqlite3, types
    from swarm.core import state as S
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE failures (brief_id TEXT, submitter TEXT, blame TEXT, cause TEXT, detail TEXT, ts TEXT, brief_head TEXT)")
    now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)",
                ("b1", "alice", "brief", "cwd_missing", f"{B.CWD_NOT_DIR}: /nope", now, "cwd: /nope"))
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)",
                ("rv-1", "rv", "brief", "cwd_missing", f"{B.CWD_NOT_DIR}: /nope", now, "cwd: /nope"))
    con.commit()
    con.close()

    posts, notes = [], []
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        tele=lambda: types.SimpleNamespace(connect=lambda ro=True: sqlite3.connect(db)),
        brief_reason=B,
        BRIEF_FIX={},
        recipient=types.SimpleNamespace(resolve=lambda sub, text, fallback: sub or fallback),
        done_push=types.SimpleNamespace(brief_text_of=lambda bid: ""),
        post=lambda st, to, text, key=None: posts.append((to, text, key)) or True,
        sw=types.SimpleNamespace(brief_note=lambda kind, bid, text, root=None: notes.append((kind, bid, text))),
    )
    st = {}
    assert S.brief_bounces(st, env=env) == "bounced 1 brief(s)"
    assert len(posts) == 1 and posts[0][0] == "alice" and posts[0][2] == "brief-b1"
    assert "point cwd: at a directory that exists" in posts[0][1]
    assert notes and notes[0][:2] == ("bounced", "b1")
    assert S.brief_bounces(st, env=env) == "" and len(posts) == 1

    from swarm.core import notify
    with sqlite3.connect(db) as con:
        con.executemany("INSERT INTO failures VALUES (?,?,?,?,?,?,?)",
                        [(bid, "alice", "brief", "missing_output", "", now, "") for bid in ("fixed", "retrying", "failed")])
    env.done_push.latest_rows = lambda: {"fixed": [now, "lane", "fixed", "ok"]}
    env.done_push.pending_bases = lambda: {"retrying"}
    env.done_push.chain_alive, env.done_push._base = notify.chain_alive, notify._base
    S.brief_bounces(st, env=env)
    assert {key: to for to, _, key in posts[1:]} == {
        "brief-fixed": "audit", "brief-retrying": "audit", "brief-failed": "alice"}


def test_add_warns_when_a_brief_names_no_ask(swarm_stack, tmp_path, capsys):
    import argparse
    from swarm import cli as swarm_cli
    st = swarm_stack({"free": lane()}, site={"asks_file": str(tmp_path / "ASKS.md")})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"; repo.mkdir()
    ns = lambda f, tid: argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                                           run=None, model=None, by=None, replace=None)
    plain = tmp_path / "noask.md"
    plain.write_text(f"cwd: {repo}\nlane: free\nEdit a.py and run the narrow test.\n")
    sw.cmd_add(ns(plain, "noask"))
    assert "warning: brief names no ask" in capsys.readouterr().out
    named = tmp_path / "named.md"
    named.write_text(f"cwd: {repo}\nlane: free\ncampaign: 107\nEdit b.py and run the narrow test.\n")
    sw.cmd_add(ns(named, "named"))
    assert "names no ask" not in capsys.readouterr().out
    mention = tmp_path / "mention.md"
    mention.write_text(f"cwd: {repo}\nlane: free\nASKS 107: edit c.py and run the narrow test.\n")
    sw.cmd_add(ns(mention, "mention"))
    assert "names no ask" not in capsys.readouterr().out


def test_add_auto_fills_campaign_from_asks_mention_or_by(swarm_stack, tmp_path, monkeypatch):
    import argparse
    from swarm import cli as swarm_cli
    st = swarm_stack({"free": lane()})
    sw = swarm_cli
    sw.ROOT = st.root
    repo = tmp_path / "repo"; repo.mkdir()
    ns = lambda f, tid, by=None: argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                                                    run=None, model=None, by=by, replace=None)
    mention = tmp_path / "m.md"
    mention.write_text(f"cwd: {repo}\nlane: free\nASKS 103 item (d): edit a.py and run the narrow test.\n")
    sw.cmd_add(ns(mention, "camp-mention"))
    assert B.parse_headers((st.root / "queue" / "camp-mention.md").read_text())[0]["campaign"] == "103"
    by = tmp_path / "b.md"
    by.write_text(f"cwd: {repo}\nlane: free\nEdit b.py and run the narrow test.\n")
    sw.cmd_add(ns(by, "camp-by", by="asks-103"))
    assert B.parse_headers((st.root / "queue" / "camp-by.md").read_text())[0]["campaign"] == "103"
    explicit = tmp_path / "e.md"
    explicit.write_text(f"cwd: {repo}\nlane: free\ncampaign: 900\nASKS 103: edit c.py and run the narrow test.\n")
    sw.cmd_add(ns(explicit, "camp-explicit"))
    assert B.parse_headers((st.root / "queue" / "camp-explicit.md").read_text())[0]["campaign"] == "900"
    camp = sw._campaign; monkeypatch.setitem(camp._CAMPAIGN_HOOKS, "brief", B)
    assert camp.auto_campaign("x", {}, "ask 2 questions; asks 30 users") == ""
    assert camp.auto_campaign("bf-912-a", {}, "see ASKS 5") == "912" and camp.auto_campaign("x", {"by": "asks-7"}, "see ASKS 5") == "7"
    assert camp.auto_campaign("res-1234-abcd", {"by": "merge_train:owner"}, "Resolve conflict; ASKS 1234 landed on main") == "", "merge-train briefs quote main-side subjects; never auto-fill from them"
    assert camp.auto_campaign("bf-1234-res", {"by": "merge_train"}, "ASKS 1234") == ""
    assert camp.brief_campaign("camp-mention", st.root) is None, "a filled-in campaign must not hold a job's own notice back"
    assert camp.brief_campaign("camp-explicit", st.root) == "900"


def test_a_resolver_brief_joins_no_campaign_by_the_commits_it_quotes(tmp_path, monkeypatch):
    from swarm.core import campaign as camp
    monkeypatch.setitem(camp._CAMPAIGN_HOOKS, "brief", B)
    quoted = "Resolve the conflict. Main side: 1a2b3c4 Merge fx-1 (ASKS 104)\n"
    (tmp_path / "queue").mkdir(); (tmp_path / "out").mkdir()
    for tid, head in (("res-x", "by: merge_train:desk\n"), ("res-y", "by: merge_train:desk\ncampaign: 104\n"), ("bf-104-a", "by: merge_train:desk\n"), ("fx-2", "by: desk\n")):
        (tmp_path / "queue" / f"{tid}.md").write_text(f"cwd: /r\nlane: any\n{head}{quoted}")
    assert camp.members("104", tmp_path) == ["bf-104-a", "fx-2", "res-y"]
    assert camp.auto_campaign("res-x", {"by": "merge_train:desk"}, quoted) == "" and camp.auto_campaign("fx-2", {"by": "desk"}, quoted) == "104"


def test_no_ask_warning_when_no_asks_file_is_set(swarm_stack):
    from swarm import cli as swarm_cli
    swarm_stack({"free": lane()}, site={"asks_file": ""})
    assert swarm_cli.ask_warning("noask", {}, "Edit a.py.") == ""
