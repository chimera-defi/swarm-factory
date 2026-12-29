"""Queued `swarm ask` jobs get one scratch directory each, and an ask whose report was written is not a noop."""
import pathlib
from conftest import git, lane, mkrepo, point_root


def test_ask_queue_uses_own_dir_and_written_report_is_not_a_noop(swarm_stack, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    st = swarm_stack({"free": lane(cap=1)})
    sw = st.load("swarm.cli")
    sw.ROOT = st.root
    monkeypatch.setattr(sw.time, "strftime", lambda fmt: "20261229120000")
    first = sw.ask_queue_fallback("first question\n")
    second = sw.ask_queue_fallback("second question\n")
    assert first != second
    homes = []
    for tid in (first, second):
        text = (st.root / "queue" / f"{tid}.md").read_text()
        cwd = pathlib.Path(text.splitlines()[0].removeprefix("cwd: "))
        assert cwd == tmp_path / "home" / ".cache" / "swarm-ask" / tid and cwd.is_dir()
        homes.append(cwd)
    assert homes[0] != homes[1]

    run = st.load("run")
    from swarm.core import telemetry as T
    point_root(st.root, run, T)
    repo = mkrepo(tmp_path / "repo")
    start = git(repo, "rev-parse", "HEAD").strip()
    before = __import__("time").time() - 5
    report = repo / "REPORT_lod-geometry-vs-pose-1229.md"
    report.write_text("report\n")
    git(repo, "add", "REPORT_lod-geometry-vs-pose-1229.md")
    git(repo, "commit", "-q", "-m", "report")
    jid = "ask-20261229142714"
    brief = "Where should geometry choice sit? See Object3D.html and return the opinion inline.\n"
    task = {"id": jid, "brief": brief, "cwd": str(repo), "start": start, "t_start": before, "opts": {}}
    (st.root / "done" / f"{jid}.md").write_text(f"cwd: {repo}\nlane: free\n{brief}")
    assert run.noop_task(task) is False
    assert run.build_noop(task, "commits=1 sha=abc dirty=0", "") is False
    assert T.ok_noop_row(jid, brief, cwd=str(repo), log_text="Committed the report.\n", start=before) is False


def test_pre_existing_report_file_does_not_flip_a_legacy_ask_row(swarm_stack, tmp_path):
    import json, os, time
    st = swarm_stack({"free": lane(cap=1)})
    run = st.load("run")
    from swarm.core import telemetry as T
    point_root(st.root, run); point_root(st.root, T)
    old = tmp_path / "old"; old.mkdir()
    rep = old / "REPORT_old.md"; rep.write_text("written before the ask\n")
    before = time.time() - 100
    os.utime(rep, (before, before))
    jid = "ask-20261229142715"
    brief = "Where should geometry choice sit? See Object3D.html and return the opinion inline.\n"
    (st.root / "done" / f"{jid}.md").write_text(f"cwd: {old}\nlane: free\n{brief}")
    start = time.time()
    assert T.ok_noop_row(jid, brief, cwd=str(old), log_text="", start=start) is True
    task = {"id": jid, "brief": brief, "cwd": str(old), "opts": {}}
    assert run.noop_task(task) is True
    rec = {"started": start, "ended": start + 5, "cwd": str(old)}
    (st.root / "out").mkdir(exist_ok=True)
    (st.root / "out" / f"{jid}.free.json").write_text(json.dumps(rec))
    now = __import__("datetime").datetime.fromtimestamp(start, __import__("datetime").timezone.utc)
    o = T.outcome(jid, "free", "ok", "no-change", now, now, [])
    assert o["fail_cause"] == "noop" and o["ok"] == 0, o


def test_committed_report_without_leftover_file_is_not_a_legacy_ask_noop(swarm_stack, tmp_path):
    import datetime as dt, json
    st = swarm_stack({"free": lane(cap=1)})
    from swarm.core import telemetry as T
    point_root(st.root, T)
    clean = tmp_path / "clean"; clean.mkdir()
    jid = "ask-20261229142716"
    brief = "Where should geometry choice sit? See Object3D.html and return the opinion inline.\n"
    (st.root / "done" / f"{jid}.md").write_text(f"cwd: {clean}\nlane: free\n{brief}")
    start = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    assert T.ok_noop_row(jid, brief, cwd=str(clean), log_text="Committed the report.\n", start=start.timestamp(), changed=["REPORT_x.md"]) is False
    rec = {"started": start.timestamp(), "ended": start.timestamp() + 5, "cwd": str(clean), "base_sha": "a" * 40, "head_sha": "b" * 40}
    (st.root / "out").mkdir(exist_ok=True)
    (st.root / "out" / f"{jid}.free.json").write_text(json.dumps(rec))
    o = T.outcome(jid, "free", "ok", "no-change", start + dt.timedelta(seconds=5), start, [])
    assert o["fail_cause"] != "noop" and o["ok"] == 1, o
