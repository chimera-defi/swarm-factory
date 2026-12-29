"""FEEDBACK af6fa0: a finished branch held rejected on its hand check, or carried into a later job,
records its disposition with a reason and leaves the ready count while the branch itself is kept."""
import datetime as dt
import os
import subprocess
import sys
import time

from conftest import REPO, commit, commit_file as _commit_file, git, lane, mkrepo


def test_finished_branches_marked_rejected_or_carried_by_leave_the_ready_count_with_their_branches_kept(swarm_stack, tmp_path, monkeypatch):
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
    for job in ("rv-hold-reject-1226", "rv-hold-carried-1226"):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        _commit_file(repo, f"{job}.py", "reviewer fix\n", job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir(); (root / "out").mkdir()
    (root / "done" / "waiting.md").write_text(f"cwd: {repo}\nDo work.\n")
    for job in ("rv-hold-reject-1226", "rv-hold-carried-1226"):
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nreview {job}\n")
    (root / "done" / "sm-later-1226.md").write_text(f"cwd: {repo}\ncarries the earlier view\n")
    (root / "STATUS.tsv").write_text(
        "2026-12-24T13:14Z\ta\trv-hold-reject-1226\tok\tcommits=1\t2026-12-24T13:14Z\n"
        "2026-12-24T13:14Z\ta\trv-hold-carried-1226\tok\tcommits=1\t2026-12-24T13:14Z\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", ("waiting", sha, ended))
    con.commit(); con.close()
    env = {**os.environ, "SWARM_ROOT": str(root)}
    def unlanded():
        state = root / "unlanded_rows.json"
        before = state.stat().st_mtime_ns if state.exists() else 0
        r = subprocess.run([sys.executable, str(REPO / "swarm"), "unlanded", "--fresh"],
                           capture_output=True, text=True, env=env)
        assert r.returncode == 0, (r.stdout, r.stderr)
        deadline = time.time() + 10
        while time.time() < deadline:
            if state.exists() and state.stat().st_mtime_ns > before: break
            time.sleep(0.05)
        r = subprocess.run([sys.executable, str(REPO / "swarm"), "unlanded"],
                           capture_output=True, text=True, env=env)
        assert r.returncode == 0, (r.stdout, r.stderr)
        return r.stdout
    body = unlanded()
    assert "rv-hold-reject-1226" in body and "rv-hold-carried-1226" in body, body
    def drop(tid, why):
        return subprocess.run([sys.executable, str(REPO / "swarm"), "drop", tid, "--why", why],
                              capture_output=True, text=True, env=env)
    r = drop("rv-hold-reject-1226", "rejected: hand check 24 of 40 right, 36 needed")
    assert r.returncode == 0, (r.stdout, r.stderr)
    r = drop("rv-hold-carried-1226", "carried by sm-later-1226: merged there")
    assert r.returncode == 0, (r.stdout, r.stderr)
    rows = (root / "dropped.tsv").read_text().splitlines()
    reject_row = [l for l in rows if l.startswith("lane/rv-hold-reject-1226-swarm\t")][-1]
    carried_row = [l for l in rows if l.startswith("lane/rv-hold-carried-1226-swarm\t")][-1]
    assert reject_row.split("\t")[1] == "rejected: hand check 24 of 40 right, 36 needed", rows
    assert carried_row.split("\t")[1].startswith("carried-by:sm-later-1226"), rows
    assert carried_row.split("\t")[2] == "sm-later-1226", rows
    for job in ("rv-hold-reject-1226", "rv-hold-carried-1226"):   # the branches themselves are kept
        out = git(repo, "rev-parse", "-q", "--verify", f"refs/heads/lane/{job}-swarm")
        assert out.strip(), out
    body = unlanded()
    assert "rv-hold-reject-1226" not in body and "rv-hold-carried-1226" not in body, body
    assert "lane/waiting-swarm" in body, body   # the rest of the ready count is untouched
