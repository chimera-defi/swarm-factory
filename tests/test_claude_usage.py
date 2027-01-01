# merged from test_asks1220_claude_usage.py
"""ASKS 1220: the Claude usage day rows (dedupe by message id, no-shrink merge), the rebuild command's rows, and the good-line filter."""
import datetime as dt
import json
import os
import pathlib
import sqlite3
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.addons import pulse
from swarm.core import telemetry_ingest as ingest
from swarm.core import telemetry_parse as P

UTC = dt.timezone.utc


def _msg(mid, day, model="claude-sonnet-5-6", inp=10, out=5, cr=2, cw=1):
    line = {"timestamp": int(dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp()), "type": "message", "message": {"role": "assistant", "id": mid, "model": model,
                                           "usage": {"input_tokens": inp, "output_tokens": out,
                                                     "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw}}}
    return json.dumps(line)


def test_dedupe_message_id_once(tmp_path):
    """The same message id in two transcripts (a session and its copy) counts once."""
    proj = tmp_path / "projects" / "p1"; proj.mkdir(parents=True)
    (proj / "a.jsonl").write_text("\n".join([_msg("m1", "2026-12-20"), _msg("m2", "2026-12-20")]) + "\n")
    (proj / "b.jsonl").write_text(_msg("m1", "2026-12-20", inp=999) + "\n")
    recs = P._claude_records(projects=str(tmp_path / "projects"), max_age_d=100)
    rows = P.claude_usage(records=recs)
    day = [r for r in rows if r["day"] == "2026-12-20"][0]
    assert day["messages"] == 2, day
    assert day["tokens_in"] == 20, day


def test_dedupe_line_key_per_file(tmp_path):
    """Messages without an id dedupe by file line, not across files."""
    proj = tmp_path / "projects" / "p1"; proj.mkdir(parents=True)
    d = json.loads(_msg("m1", "2026-12-20")); d["message"].pop("id"); d.pop("message_id", None)
    (proj / "a.jsonl").write_text(json.dumps(d) + "\n" + json.dumps(d) + "\n")
    recs = P._claude_records(projects=str(tmp_path / "projects"), max_age_d=100)
    rows = P.claude_usage(records=recs)
    day = [r for r in rows if r["day"] == "2026-12-20"][0]
    assert day["messages"] == 2  # two lines, two records: the id is absent, the line key keeps them apart


def test_noshrink_merge(tmp_path):
    """A later partial scan never shrinks a day: smaller new values keep the old row, larger ones replace it."""
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE claude_usage (day TEXT, model TEXT, messages INTEGER, tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER, cost_usd REAL, PRIMARY KEY (day, model))")
    big = dict(day="2026-12-20", model="claude-sonnet-5-6", messages=10, tokens_in=100, tokens_out=50, cache_read=20, cache_write=10, cost_usd=1.0)
    cols = ("day", "model", "messages", "tokens_in", "tokens_out", "cache_read", "cache_write", "cost_usd")
    ingest._merge_claude_noshrink(con, "claude_usage", ("day", "model"), cols, [big])
    small = dict(big); small.update(messages=1, tokens_in=1, tokens_out=1, cache_read=1, cache_write=1, cost_usd=0.01)
    ingest._merge_claude_noshrink(con, "claude_usage", ("day", "model"), cols, [small])
    row = con.execute("SELECT messages, tokens_in, tokens_out, cache_read, cache_write, cost_usd FROM claude_usage").fetchone()
    assert row == (10, 100, 50, 20, 10, 1.0), row
    bigger = dict(big); bigger.update(messages=20, tokens_in=200)
    ingest._merge_claude_noshrink(con, "claude_usage", ("day", "model"), cols, [bigger])
    row = con.execute("SELECT messages, tokens_in FROM claude_usage").fetchone()
    assert row == (20, 200), row


def test_good_file_filter():
    assert pulse._good_file("src/a.py")
    assert pulse._good_file("src/data_helper.py")
    assert not pulse._good_file("vendor/x.py")
    assert not pulse._good_file("node_modules/x/index.js")
    assert not pulse._good_file("dist/bundle.js")
    assert not pulse._good_file("generated/gen.py")
    assert not pulse._good_file("data/rows.csv")
    assert not pulse._good_file("src/x.lock")
    assert not pulse._good_file("package-lock.json")
    assert not pulse._good_file("uv.lock")
    assert pulse._good_file("tests/test_x.py")
    assert not pulse._good_file("src/readme.md")
    assert not pulse._good_file("src/config.json")
    assert not pulse._good_file("src/settings.yaml")
    assert not pulse._good_file("src/Makefile")


def _git(root, *a, env=None):
    e = dict(os.environ); e.update(env or {})
    r = subprocess.run(["git", "-C", str(root), *a], capture_output=True, text=True, env=e)
    return r


def test_good_lines_source_pathspec_is_case_insensitive(tmp_path):
    """The git pathspec prefilter does not drop an uppercase source extension."""
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    old = "2026-12-20T00:00:00+00:00"
    env = {"GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old}
    (repo / "src").mkdir(); (repo / "src" / "UPPER.PY").write_text("kept\n")
    (repo / "notes.md").write_text("not source\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "source", env=env)
    per, partial = pulse.good_lines(repo, dt.datetime(2026, 12, 25, tzinfo=UTC), 8)
    assert per.get("2026-12-20") == 1, per


def test_good_lines_pathspec_keeps_full_merged_history(tmp_path):
    """A side-branch source commit still counts when the merge tree matches main for that path; pathspec filtering must use full history."""
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    t0 = dt.datetime(2026, 12, 20, tzinfo=UTC)
    def env(hours): return {"GIT_AUTHOR_DATE": (t0 + dt.timedelta(hours=hours)).isoformat(), "GIT_COMMITTER_DATE": (t0 + dt.timedelta(hours=hours)).isoformat()}
    (repo / "src").mkdir(); (repo / "src" / "a.py").write_text("base\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "base", env=env(-1))
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "src" / "a.py").write_text("base\none\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "side-one", env=env(1))
    _git(repo, "checkout", "-q", "main")
    (repo / "src" / "a.py").write_text("base\none\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "main-one", env=env(2))
    _git(repo, "merge", "--no-ff", "-q", "-m", "merge side", "side", env=env(3))
    per, partial = pulse.good_lines(repo, t0 + dt.timedelta(days=5), 8)
    assert per.get("2026-12-20") == 2, per


def test_good_lines_filter_and_survival(tmp_path):
    """Good lines count only source lines still present 24 h later; generated/lock/data lines never count; a reverted line does not."""
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    old = "2026-12-20T00:00:00+00:00"
    env = {"GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old}
    (repo / "src").mkdir(); (repo / "src" / "a.py").write_text("one\ntwo\n")
    (repo / "generated").mkdir(); (repo / "generated" / "g.py").write_text("x\n")
    (repo / "vendor").mkdir(); (repo / "vendor" / "v.py").write_text("y\n")
    (repo / "data").mkdir(); (repo / "data" / "d.csv").write_text("a\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "base", env=env)
    (repo / "src" / "a.py").write_text("one\ntwo\nthree\nkept\n")
    (repo / "generated" / "g.py").write_text("x\nnewgen\n")
    (repo / "vendor" / "v.py").write_text("y\nnewvend\n")
    (repo / "data" / "d.csv").write_text("a\nnewdata\n")
    (repo / "src" / "gone.py").write_text("temporary\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "add", env=env)
    (repo / "src" / "a.py").write_text("one\ntwo\nthree\n")
    (repo / "src" / "gone.py").unlink()
    _git(repo, "add", "."); _git(repo, "commit", "-m", "revert", env=env)
    later = dt.datetime(2026, 12, 25, tzinfo=UTC)
    per, partial = pulse.good_lines(repo, later, 8)
    assert per.get("2026-12-20") == 3, per


def test_good_lines_ties_and_diff_like_content(tmp_path):
    """Same-timestamp commits keep branch order for the 24 h tip; control bytes and '++' lines do not corrupt or inflate the count."""
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    t0 = dt.datetime(2026, 12, 20, tzinfo=UTC)
    def env(ts): return {"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts}
    e0, e1 = env(t0.isoformat()), env((t0 + dt.timedelta(hours=1)).isoformat())
    et = env((t0 + dt.timedelta(hours=25)).isoformat())
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("one\ntwo\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "base", env=e0)
    (repo / "src" / "a.py").write_text("one\ntwo\nthree\n++like\nctrl\x01body\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "add", env=e1)
    for i in range(10):
        _git(repo, "checkout", "-B", "side", "HEAD~", env=et)
        (repo / "side.py").write_text(f"side{i}\n")
        _git(repo, "add", "."); _git(repo, "commit", "-m", f"side{i}", env=et)
        side = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main", env=et)
        (repo / "main.py").write_text("main\n")
        _git(repo, "add", "."); _git(repo, "commit", "-m", f"main{i}", env=et)
        pre = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "merge", "--no-ff", "-m", f"merge{i}", side, env=et)
        head = _git(repo, "rev-parse", "HEAD").stdout.strip()
        if head < max(side, pre): break
    else:
        pytest.fail("no same-timestamp tie where branch head is not max sha")
    per, partial = pulse.good_lines(repo, t0 + dt.timedelta(days=5), 8)
    assert per.get("2026-12-20") == 4, per
    assert per.get("2026-12-21") == 2, per


def test_good_lines_skips_renamed_file_edits(tmp_path):
    """Lines added by a rename diff do not count, matching the numstat-based count."""
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@t"); _git(repo, "config", "user.name", "t")
    t0 = dt.datetime(2026, 12, 20, tzinfo=UTC)
    def env(ts): return {"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts}
    (repo / "src").mkdir()
    (repo / "src" / "old.py").write_text("one\ntwo\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "base", env=env(t0.isoformat()))
    _git(repo, "mv", "src/old.py", "src/new.py")
    (repo / "src" / "new.py").write_text("one\ntwo\nthree\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "rename", env=env((t0 + dt.timedelta(hours=1)).isoformat()))
    (repo / "src" / "old.py").write_text("one\ntwo\n")
    _git(repo, "add", "."); _git(repo, "commit", "-m", "restore", env=env((t0 + dt.timedelta(hours=2)).isoformat()))
    per, partial = pulse.good_lines(repo, t0 + dt.timedelta(days=5), 8)
    assert per.get("2026-12-20") == 4, per
