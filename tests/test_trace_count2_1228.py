"""ASKS 1080 trace hand-count fixes: build names vs brief_type, hand-queued review ask, one landing per merge, token-burning held attempts."""
import datetime as dt
import json

import pytest

from swarm.addons import views
from swarm.core import telemetry as T, telemetry_ingest as ingest
from swarm.core import telemetry_parse as P


@pytest.fixture
def trace_db(tmp_path, monkeypatch):
    routing = tmp_path / "routing.json"
    routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T.routing, "PATH", routing)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    con = T.connect()
    try:
        yield con, tmp_path
    finally:
        con.close()


def _job(con, rid, job, *, brief_id=None, ended, ask="1080", kind="work", brief_type="build", head=None, base=None):
    con.execute("""INSERT INTO jobs (id,job,lane,brief_id,kind,brief_type,ended,ok,success,head_sha,base_sha,ask_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, job, "commandcode", brief_id or job, kind, brief_type, ended, 1, 1, head, base, ask))


def test_a_build_named_bf_stays_a_build_even_when_brief_type_was_review(trace_db):
    con, root = trace_db
    merge = "d609f96531" + "0" * 30
    for job in ("bf-lane-autocap2-1228", "bf-box-first-place-1228b"):
        _job(con, "j-" + job, job, ended="2026-12-28T07:00Z", brief_type="review")
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts) VALUES (?,?,?,?,?,?,?,?)",
                    (job, "/repo/swarm/.git", f"lane/{job}-swarm", merge if job.endswith("autocap2-1228") else "e" * 40, "j-" + job,
                     "proof", "2026-12-28T08:00Z", "2026-12-28T08:01Z"))
    con.commit()
    data = views.trace_data(con, 1080, root=root)
    assert set(data["briefs"]) == {"bf-lane-autocap2-1228", "bf-box-first-place-1228b"}
    assert {r["brief_id"] for r in data["landing"] if r["state"] == "landed"} == set(data["briefs"])
    assert {r["brief_type"] for r in data["jobs"]} == {"build"}
    assert T.brief_type("bf-lane-autocap2-1228", "Trade the cap for a safer default. The review noted a regression.") == "build"


def test_hand_queued_review_takes_its_own_campaign_header_and_backfills_nulls(trace_db):
    con, root = trace_db
    (root / "done").mkdir()
    text = "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nReview the merge.\n"
    (root / "done" / "rv-cap1080-merge-1228.md").write_text(text)
    con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,ended,ok,ask_id) VALUES (?,?,?,?,?,?,1,NULL)",
                ("r1", "rv-cap1080-merge-1228", "commandcode", "rv", "review", "2026-12-28T07:00Z"))
    con.commit()
    now = dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc)
    start = now - dt.timedelta(minutes=5)
    assert ingest.outcome("rv-cap1080-merge-1228", "commandcode", "ok", "VERDICT: land", now, start, set())["ask_id"] == "1080"
    ingest._fill_trace(con, now=now, days=7)
    assert con.execute("SELECT ask_id FROM jobs WHERE job='rv-cap1080-merge-1228'").fetchone() == ("1080",)


def test_a_brief_and_its_replay_sharing_one_merge_count_as_one_landing(trace_db):
    con, root = trace_db
    merge = "d609f96531" + "0" * 30
    for job in ("bf-capclamp-1228", "rb-swarm-bf-capclamp-1228"):
        _job(con, "j-" + job, job, ended="2026-12-28T07:00Z")
        con.execute("INSERT INTO lands (brief_id,repo,branch,merge_sha,job_row_id,basis,ts,proof_ts) VALUES (?,?,?,?,?,?,?,?)",
                    (job, "/repo/swarm/.git", f"lane/{job}-swarm", merge, "j-" + job, "proof",
                     "2026-12-28T08:00Z", "2026-12-28T08:01Z"))
    con.commit()
    data = views.trace_data(con, 1080, root=root)
    landed = [r for r in data["landing"] if r["state"].startswith("landed")]
    assert len(landed) == 1 and landed[0]["brief_id"] == "bf-capclamp-1228" and landed[0]["merge_sha"] == merge
    assert data["totals"]["landed"] == 1


def test_a_held_attempt_that_used_its_own_tokens_has_a_jobs_row_and_quoted_lines_do_not_count(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (root / "done" / "bf-lane-autocap2-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the cap.\n")
    (root / "done" / "bf-quoted-held-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    t0 = 1798438633   # 2026-12-28 06:17:13Z
    (root / "out" / "bf-lane-autocap2-1228.commandcode.log").write_text(
        f"sandbox ssh job15.bf-lane-autocap2-1228 rc=0\nbox-speed tps=66.57 t0={t0}\n"
        f"box-tokens in=184523 out=53112 cache=4373760 cr=4373760 cw=0 reason=37572 model=commandcode/deepseek/deepseek-v4.1-flash "
        f"variant=default gen_ms=772518 gen_tok=53112 t0={t0} tool_calls=62\n"
        f"box-tokens in=777 out=666 cache=0 t0={t0 + 30}\n"
        "box-tokens in=999 out=888 cache=0 t0=1700000000\n"
        f"box-resources mem_kb=1423764 cpu_s=208.74 t0={t0}\n")
    (root / "out" / "bf-quoted-held-1228.commandcode.log").write_text(
        "sandbox ssh job16.bf-quoted-held-1228 rc=0\n"
        "the report quoted:\nbox-tokens in=111 out=222 cache=0 t0=1798441230\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T06:17Z\tcommandcode\tbf-lane-autocap2-1228\tstart",
        "2026-12-28T06:30Z\tcommandcode\tbf-lane-autocap2-1228\theld\toffload blocked, needs host",
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-held-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-held-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
    assert T.ingest(now, lanes, db=root / "missing-opencode.db") == 1
    con = T.connect()
    try:
        row = con.execute("SELECT job,lane,tokens_in,tokens_out,ask_id,brief_type FROM jobs").fetchall()
        assert row == [("bf-lane-autocap2-1228", "commandcode", 184523, 53112, "1080", "build")], row
    finally:
        con.close()


def test_a_quoted_line_inside_the_window_is_not_charged_to_the_attempt(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (root / "done" / "bf-quoted-in-window-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    own = 1798440000      # outside it: a rerun of another attempt
    (root / "out" / "bf-quoted-in-window-1228.commandcode.log").write_text(
        "sandbox ssh job17.bf-quoted-in-window-1228 rc=0\n"
        "the report quoted another job:\n"
        f"box-tokens in=111 out=222 cache=0 t0={inside}\n"
        f"box-speed tps=9.99 t0={inside}\nbox-tokens in=333 out=444 cache=0 t0={inside}\n"
        f"box-speed tps=1.23 t0={own}\nbox-tokens in=555 out=666 cache=7 cr=7 cw=0 reason=1 model=m/v variant=d "
        f"gen_ms=1 gen_tok=1 t0={own} tool_calls=1\n"
        f"box-resources mem_kb=1 cpu_s=1.00 t0={own}\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-in-window-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-in-window-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
    T.ingest(now, lanes, db=root / "missing-opencode.db")
    con = T.connect()
    try:
        rows = con.execute("SELECT job,tokens_in,tokens_out FROM jobs").fetchall()
        assert rows == [], rows
    finally:
        con.close()


def test_a_quoted_line_at_the_end_of_the_log_inside_the_window_is_not_charged(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    (root / "done" / "bf-quoted-eof-1228.md").write_text(
        "cwd: /w/swarm\nlane: commandcode\ncampaign: ASKS 1080\nFix the quote.\n")
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    (root / "out" / "bf-quoted-eof-1228.commandcode.log").write_text(
        "sandbox ssh job18.bf-quoted-eof-1228 rc=0\n"
        "the report quoted:\n"
        f"box-tokens in=111 out=222 cache=0 t0={inside}\n")
    (root / "STATUS.tsv").write_text("\n".join([
        "2026-12-28T07:00Z\tcommandcode\tbf-quoted-eof-1228\tstart",
        "2026-12-28T07:30Z\tcommandcode\tbf-quoted-eof-1228\theld\toffload blocked, needs host",
    ]) + "\n")
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setattr(T.routing, "PATH", root / "routing.json")
    now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
    T.ingest(now, lanes, db=root / "missing-opencode.db")
    con = T.connect()
    try:
        rows = con.execute("SELECT job,tokens_in,tokens_out FROM jobs").fetchall()
        assert rows == [], rows
    finally:
        con.close()


def test_a_quoted_pair_before_the_wrappers_speedless_closing_line_is_not_charged(tmp_path, monkeypatch):
    root = tmp_path
    lanes = {"commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "gateway": "commandcode", "cap": 1}}
    for d in ("done", "out", "taken", "queue", "work"):
        (root / d).mkdir()
    (root / "routing.json").write_text(json.dumps({"lanes": lanes}))
    inside = 1798441800   # 07:10Z, inside the 07:00-07:30 window
    own = 1798441500     # 07:05Z, inside the window
    (root / "out" / "bf-quoted-pair-1228.commandcode.log").write_text(
        "sandbox ssh job19.bf-quoted-pair-1228 rc=0\njob output:\n"
        f"box-speed tps=9.99 t0={inside}\nbox-tokens in=111 out=222 cache=0 t0={inside}\n"
        f"box-tokens in=5 out=0 cache=0 cr=0 cw=0 reason=0 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own} tool_calls=1\n")
    monkeypatch.setattr(P, "ROOT", root)
    st = dt.datetime(2026, 12, 28, 7, 0, tzinfo=dt.timezone.utc)
    en = dt.datetime(2026, 12, 28, 7, 30, tzinfo=dt.timezone.utc)
    d = P.box_line("bf-quoted-pair-1228", "commandcode", st, en, log=False, root=root)
    assert d is not None and (d["in"], d["out"]) == (5, 0), d


def test_a_copy_of_another_jobs_line_after_the_trailer_does_not_lose_the_wrappers_own():
    own, other = 1798441500, 1700000000
    text = (f"sandbox ssh job20 rc=0\nbox-speed tps=1.00 t0={own}\n"
            f"box-tokens in=5 out=6 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own}\n"
            f"box-tokens in=999 out=888 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={other}\n"
            f"box-resources mem_kb=1 cpu_s=1.00 t0={own}\n")
    m = P._wrapper_trailer(text)
    assert m is not None and (m.group(1), m.group(2)) == ("5", "6")


@pytest.mark.parametrize("lag", [0, 1, 2, 120])
def test_the_wrappers_line_is_kept_when_the_sampler_started_a_little_earlier(lag):
    own = 1798441500
    text = (f"sandbox ssh job21 rc=0\nbox-speed tps=1.00 t0={own}\n"
            f"box-tokens in=5 out=6 cache=0 cr=0 cw=0 reason=1 model=m/v variant=d gen_ms=1 gen_tok=1 t0={own}\n"
            f"box-resources mem_kb=1 cpu_s=1.00 t0={own - lag}\n")
    m = P._wrapper_trailer(text)
    assert m is not None and (m.group(1), m.group(2)) == ("5", "6")


def test_an_old_log_without_reason_fields_keeps_the_trailer_under_its_own_speed_line():
    from swarm.core.telemetry_parse import _wrapper_trailer
    text = ("sandbox agent37 x\nwork\nbox-speed tps=22.08 t0=1797918791\n"
            "box-tokens in=131643 out=4178 cache=0 t0=1797918791\nbox-resources mem_kb=1 cpu_s=1.0 t0=1797918791\n")
    assert _wrapper_trailer(text, 0).group(1) == "131643"
