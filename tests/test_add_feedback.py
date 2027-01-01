# merged from test_fb_lander_1229.py
"""Feedback rows of 1229 (lander): an unpushed cwd warns at add; box job commits leave tool state out."""
import subprocess

from conftest import git, mkrepo
from test_add_intake_guards import _add, _brief, _cli
from swarm.boxes import job


def test_add_warns_when_cwd_head_has_commits_not_on_any_remote(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "init", "-q", "--bare", str(tmp_path / "remote.git"))
    git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
    _add(sw, tmp_path, "unpushed", _brief(repo, "Change one line and run the narrow test.\n"))
    err = capsys.readouterr().err
    assert "not on any remote" in err and str(repo) in err
    assert (st.root / "queue" / "unpushed.md").exists()


def test_add_says_nothing_when_the_repo_has_no_remote_at_all(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    _add(sw, tmp_path, "noremote", _brief(repo, "Change one line and run the narrow test.\n"))
    err = capsys.readouterr().err
    assert "not on any remote" not in err, err
    assert (st.root / "queue" / "noremote.md").exists()


def test_box_commit_staging_leaves_hyperframes_cache_out(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / ".hyperframes").mkdir()
    (repo / ".hyperframes" / "history.json").write_text("{}\n")
    (repo / "app.py").write_text("print(1)\n")
    subprocess.run(f"git add -A {job.EXCL}", shell=True, cwd=repo, check=True)
    staged = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=repo, capture_output=True, text=True).stdout.split()
    assert staged == ["app.py"]


def test_worktree_line_asks_each_pass_claim_to_name_its_test_and_gap(monkeypatch):
    from types import SimpleNamespace
    from swarm.core import gates
    monkeypatch.setattr(gates, "_run", SimpleNamespace(base=lambda t: t))
    line = gates.frame_context("/repo", ("/repo", "/wt", "lane/x-swarm"))
    assert "Each PASS claim in your report names the test that showed it and what that test does NOT cover." in line

# merged from test_ask_scratch_1229.py
"""Queued `swarm ask` jobs get one scratch directory each, and an ask whose report was written is not a noop."""
import pathlib
from conftest import git as _askscratch1229_git, lane, mkrepo as _askscratch1229_mkrepo, point_root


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
    repo = _askscratch1229_mkrepo(tmp_path / "repo")
    start = _askscratch1229_git(repo, "rev-parse", "HEAD").strip()
    before = __import__("time").time() - 5
    report = repo / "REPORT_lod-geometry-vs-pose-1229.md"
    report.write_text("report\n")
    _askscratch1229_git(repo, "add", "REPORT_lod-geometry-vs-pose-1229.md")
    _askscratch1229_git(repo, "commit", "-q", "-m", "report")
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
