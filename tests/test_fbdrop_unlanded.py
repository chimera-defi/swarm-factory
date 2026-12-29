"""The unlanded listing: rows behind the count, plus reviewer branches holding code."""
import datetime as dt
import json
import os
import subprocess
import sys
import time

import pytest

from conftest import REPO, commit, commit_file as _commit_file, git, lane, mkrepo


def test_swarm_unlanded_lists_the_counted_jobs_and_unmerged_rv_branches(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"
    root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    git(repo, "checkout", "-q", "-b", "lane/waiting-swarm", "main")
    sha = commit(repo, "waiting", when)
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "lane/rv-hold-count-1226-swarm", "main")
    _commit_file(repo, "rv-fix.py", "reviewer fix\n", "rv fix", when)
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-q", "-b", "lane/rv-report-only-swarm", "main")
    _commit_file(repo, "reports/NOTES.md", "notes\n", "rv note", when)
    git(repo, "checkout", "-q", "main")
    (root / "done").mkdir(); (root / "out").mkdir()
    (root / "done" / "waiting.md").write_text(f"cwd: {repo}\nDo work.\n")
    p = root / "out" / "rv-waiting.x.log"
    p.write_text("VERDICT: fix\n")
    os.utime(p, (when, when))
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", ("waiting", sha, ended))
    con.commit(); con.close()
    counted = pulse.done_unlanded(root, now)
    assert (counted["n"], counted["unread"]) == (1, 0), counted
    r = subprocess.run([sys.executable, str(REPO / "swarm"), "unlanded"],
                       capture_output=True, text=True, env={**os.environ, "SWARM_ROOT": str(root)})
    assert r.returncode == 0, (r.stdout, r.stderr)
    lines = r.stdout.strip().splitlines()
    assert lines[0].startswith("id\trepo\tbranch\tage\tverdict\treason"), lines
    body = "\n".join(lines[1:])
    assert "waiting" in body and "lane/waiting-swarm" in body and "fix" in body, r.stdout
    assert "rv-hold-count-1226" in body and "lane/rv-hold-count-1226-swarm" in body, r.stdout
    assert "rv-report-only" not in body, r.stdout


def _ready_root(tmp_path):
    from swarm.core import telemetry as T
    root = tmp_path / "swarm"; root.mkdir()
    con = T.connect(path=root / "telemetry.db")
    con.close()
    return root


def _run_swarm_unlanded(root, *args):
    return subprocess.run([sys.executable, str(REPO / "swarm"), "unlanded", *args],
                          capture_output=True, text=True, env={**os.environ, "SWARM_ROOT": str(root)})


def test_concurrent_callers_share_one_unlanded_scan(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    counter = tmp_path / "scans.txt"
    script = """
import pathlib, sys, time
from swarm.addons import unlanded
root, counter = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
row = {"id": "shared", "repo": "r", "branch": "lane/shared-swarm", "age": "1.0h", "verdict": "none", "reason": "test"}
def scan(r, now=None):
    with open(counter, "a") as fh: fh.write("scan")
    time.sleep(0.5)
    return [row]
unlanded.unlanded_rows = scan
unlanded.print_rows(root)
"""
    env = {**os.environ, "SWARM_ROOT": str(root), "PYTHONPATH": str(REPO / "src")}
    first = subprocess.Popen([sys.executable, "-c", script, str(root), str(counter)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    deadline = time.time() + 10
    while not counter.exists() and time.time() < deadline: time.sleep(0.02)
    assert counter.exists(), "first caller did not start its scan"
    second = subprocess.Popen([sys.executable, "-c", script, str(root), str(counter)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    out1, err1 = first.communicate(timeout=15)
    out2, err2 = second.communicate(timeout=15)
    assert counter.read_text().splitlines() == ["scan"], "one scan for both callers"
    assert "shared" in out1 and "shared" in out2
    assert "ago" not in err1 and "ago" in err2


def test_unlanded_serves_fresh_cached_rows_with_age_on_stderr(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    rows = [{"id": "cached", "repo": "r", "branch": "lane/cached-swarm", "age": "2.0h", "verdict": "none", "reason": "cached row"}]
    (root / "unlanded_rows.json").write_text(json.dumps({"at": time.time() - 30, "rows": rows}))
    r = _run_swarm_unlanded(root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "cached" in r.stdout and "old" not in r.stdout
    assert len(r.stderr.splitlines()) == 1 and "ago" in r.stderr, r.stderr


def test_unlanded_old_rows_rescan_and_broken_state_rescans(tmp_path):
    root = _ready_root(tmp_path)
    rows = [{"id": "oldrow", "repo": "r", "branch": "lane/oldrow-swarm", "age": "2.0h", "verdict": "none", "reason": "old"}]
    (root / "unlanded_rows.json").write_text(json.dumps({"at": time.time() - 601, "rows": rows}))
    r = _run_swarm_unlanded(root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "oldrow" not in r.stdout
    state = json.loads((root / "unlanded_rows.json").read_text())
    assert state["rows"] == [] and time.time() - state["at"] < 60
    (root / "unlanded_rows.json").write_text("{broken")
    r = _run_swarm_unlanded(root)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert json.loads((root / "unlanded_rows.json").read_text())["rows"] == []


def _wait_for_state(root, pred, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try: state = json.loads((root / "unlanded_rows.json").read_text())
        except (OSError, ValueError): state = None
        if state is not None and pred(state): return state
        time.sleep(0.05)
    raise AssertionError(f"background scan did not finish: {state!r}")


def test_unlanded_fresh_returns_cached_rows_and_scans_in_background(tmp_path):
    root = _ready_root(tmp_path)
    rows = [{"id": "stale", "repo": "r", "branch": "lane/stale-swarm", "age": "2.0h", "verdict": "none", "reason": "fresh cache"}]
    old_at = time.time() - 5
    (root / "unlanded_rows.json").write_text(json.dumps({"at": old_at, "rows": rows}))
    t0 = time.monotonic()
    r = _run_swarm_unlanded(root, "--fresh")
    assert time.monotonic() - t0 < 4, "fresh scan waited in the foreground"
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "stale" in r.stdout and "background" in r.stderr, (r.stdout, r.stderr)
    state = _wait_for_state(root, lambda s: s["at"] > old_at)
    assert state["rows"] == []


def test_unlanded_fresh_returns_cached_rows_without_telemetry(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    rows = [{"id": "cached", "repo": "r", "branch": "lane/cached-swarm", "age": "2.0h", "verdict": "none", "reason": "no db"}]
    old_at = time.time() - 700
    (root / "unlanded_rows.json").write_text(json.dumps({"at": old_at, "rows": rows}))
    r = _run_swarm_unlanded(root, "--fresh")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "cached" in r.stdout and "background" in r.stderr, (r.stdout, r.stderr)


def test_unlanded_fresh_background_scan_is_one_shared_scan(tmp_path):
    root = tmp_path / "swarm"; root.mkdir()
    counter = tmp_path / "scans.txt"
    script = """
import pathlib, sys, time
from swarm.addons import unlanded
root, counter = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
row = {"id": "shared", "repo": "r", "branch": "lane/shared-swarm", "age": "1.0h", "verdict": "none", "reason": "test"}
def scan(r, now=None):
    with open(counter, "a") as fh: fh.write("scan")
    time.sleep(0.5)
    return [row]
unlanded.unlanded_rows = scan
unlanded.print_rows(root, fresh=True)
"""
    env = {**os.environ, "SWARM_ROOT": str(root), "PYTHONPATH": str(REPO / "src")}
    t0 = time.monotonic()
    first = subprocess.run([sys.executable, "-c", script, str(root), str(counter)], capture_output=True, text=True, env=env, timeout=15)
    second = subprocess.run([sys.executable, "-c", script, str(root), str(counter)], capture_output=True, text=True, env=env, timeout=15)
    assert time.monotonic() - t0 < 3, "fresh callers waited for the scan"
    assert first.returncode == 0 and second.returncode == 0, (first.stderr, second.stderr)
    assert "background" in first.stderr and "background" in second.stderr
    _wait_for_state(root, lambda s: [r["id"] for r in s["rows"]] == ["shared"])
    assert counter.read_text().splitlines() == ["scan"], "one background scan for both callers"


def test_unlanded_failed_scan_keeps_old_state_and_shows_error(tmp_path, monkeypatch, capsys):
    from swarm.addons import unlanded
    root = tmp_path / "swarm"; root.mkdir()
    old = json.dumps({"at": time.time() - 700, "rows": [{"id": "keep", "repo": "r", "branch": "lane/keep-swarm", "age": "1.0h", "verdict": "none", "reason": "old"}]})
    (root / "unlanded_rows.json").write_text(old)
    monkeypatch.setattr(unlanded, "unlanded_rows", lambda root, now=None: (_ for _ in ()).throw(RuntimeError("scan boom")))
    with pytest.raises(RuntimeError, match="scan boom"):
        unlanded.print_rows(root)
    assert "scan boom" in capsys.readouterr().err
    assert (root / "unlanded_rows.json").read_text() == old
    err = json.loads((root / ".unlanded_error.json").read_text())
    assert "scan boom" in err["error"]


def test_done_but_not_landed_reads_the_status_sha_when_telemetry_has_no_head(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()}, repos={"unowned": ["old"]})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "live"
    (root / "done").mkdir(parents=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    now = dt.datetime.now(dt.timezone.utc)
    app = mkrepo(tmp_path / "app")
    git(app, "checkout", "-q", "-b", "lane/legacy-swarm", "main")
    sha = commit(app, "legacy", now.timestamp() - 8 * 3600)
    git(app, "checkout", "-q", "main")
    (root / "done" / "legacy.md").write_text(f"cwd: {app}\n")
    (root / "STATUS.tsv").write_text(f"00:00Z\ta\tlegacy\tok\tcommits=1 sha={sha[:7]} dirty=0\n")
    con = T.connect()
    con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, '', '', ?)",
                ("legacy", pulse.iso_minute(now - dt.timedelta(hours=8))))
    con.commit()
    con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0)


def test_reviewer_report_only_branches_in_any_report_format_do_not_count(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    branches = {
        "rv-report-txt": "reports/NOTES.txt",
        "rv-review-txt": "REVIEW.txt",
        "rv-audit-json": "reports/AUDIT.json",
        "rv-code-fix": "rv-fix.py",
        "rv-reports-py": "reports.py",
    }
    for job, rel in branches.items():
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        _commit_file(repo, rel, "review\n", job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    for job in branches:
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nReview.\n")
    T.connect().close()
    from swarm.addons import unlanded
    rows = unlanded.unlanded_rows(root, now)
    ids = {r["id"] for r in rows}
    assert {"rv-code-fix", "rv-reports-py"} <= ids, rows
    assert not ({"rv-report-txt", "rv-review-txt", "rv-audit-json"} & ids), rows


def test_unlanded_batches_git_reads_across_jobs_in_a_repo(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    from swarm.core.landing import state as ls
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    shas = {}
    for j in range(5):
        job = f"batch-{j}"
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = commit(repo, job, when)
        git(repo, "checkout", "-q", "main")
        (root / "done").mkdir(exist_ok=True)
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo {job}\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    calls, real = [], ls.git_process
    def counted(repo, *a, **kw):
        calls.append(a)
        return real(repo, *a, **kw)
    monkeypatch.setattr(ls, "git_process", counted)
    from swarm.addons import unlanded
    rows = unlanded.unlanded_rows(root, now)
    assert len(rows) == 5, rows
    assert sum(1 for a in calls if a[:2] == ("rev-parse", "--verify")) <= 2, calls
    assert sum(1 for a in calls if a and a[0] == "diff") == 0, calls
    assert len(calls) <= 20, calls


def test_unlanded_repo_cache_is_kept_apart_from_the_full_cache(tmp_path):
    root = _ready_root(tmp_path)
    rows = [{"id": "in-app", "repo": "app", "branch": "lane/in-app-swarm", "age": "2.0h", "verdict": "none", "reason": "x"}]
    (root / "unlanded_rows-app.json").write_text(json.dumps({"at": time.time() - 10, "rows": rows}))
    r = _run_swarm_unlanded(root, "--repo", "app")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "in-app" in r.stdout and "ago" in r.stderr, (r.stdout, r.stderr)
    assert not (root / "unlanded_rows.json").exists()


def test_unlanded_repo_filter_from_cached_rows(tmp_path):
    root = _ready_root(tmp_path)
    rows = [{"id": "in-app", "repo": "app", "branch": "lane/in-app-swarm", "age": "2.0h", "verdict": "none", "reason": "x"},
            {"id": "in-other", "repo": "other", "branch": "lane/in-other-swarm", "age": "2.0h", "verdict": "none", "reason": "y"}]
    (root / "unlanded_rows.json").write_text(json.dumps({"at": time.time() - 10, "rows": rows}))
    r = _run_swarm_unlanded(root, "--repo", "/repos/app")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "in-app" in r.stdout and "in-other" not in r.stdout, r.stdout


def test_repo_cache_prefers_the_newer_repo_scan_over_the_full_cache(tmp_path, capsys):
    from swarm.addons import unlanded
    root = _ready_root(tmp_path)
    now = time.time()
    def row(ident):
        return {"id": ident, "repo": "app", "branch": f"lane/{ident}-swarm", "age": "2.0h", "verdict": "none", "reason": "x"}
    (root / "unlanded_rows.json").write_text(json.dumps({"at": now - 30, "rows": [row("global-scan")]}))
    state = root / "unlanded_rows-app.json"
    state.write_text(json.dumps({"at": now - 2, "rows": [row("repo-scan")]}))
    assert unlanded._print_cached(root, state, "app", fresh=False)
    out = capsys.readouterr().out
    assert "repo-scan" in out and "global-scan" not in out, out
    assert unlanded._print_cached(root, state, "app", fresh=True, started=False)
    out = capsys.readouterr().out
    assert "repo-scan" in out and "global-scan" not in out, out


def test_ten_known_landed_branches_are_not_listed(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    jobs = [f"landed-{i}" for i in range(10)]
    for i, job in enumerate(jobs):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        _commit_file(repo, f"mod_{i}.py", f"value = {i}\n", job, when)
        git(repo, "checkout", "-q", "main")
    for i, job in enumerate(jobs):   # same content on main under different commits/time/subjects: content, not ancestry
        _commit_file(repo, f"mod_{i}.py", f"value = {i}\n", f"port {i}", when + 60 + i)
    (root / "done").mkdir()
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job in jobs:
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo {job}\n")
        sha = git(repo, "rev-parse", f"lane/{job}-swarm").strip()
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    t0 = time.monotonic()
    rows = unlanded_rows_for_ten(root, now)
    took = time.monotonic() - t0
    assert rows == [], rows
    assert len(git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/lane/").splitlines()) == 10
    assert took < 10, took


def unlanded_rows_for_ten(root, now):
    from swarm.addons import unlanded
    return unlanded.unlanded_rows(root, now)
