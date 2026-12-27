"""The unlanded listing: rows behind the count, plus reviewer branches holding code."""
import datetime as dt
import os
import subprocess
import sys
import time

from conftest import REPO, commit, git, lane, mkrepo


def _commit_file(repo, rel, text, msg, when):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(repo, "add", rel)
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    git(repo, "commit", "-qm", msg, env=e)
    return git(repo, "rev-parse", "HEAD").strip()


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
