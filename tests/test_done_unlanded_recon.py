import datetime as dt
import pathlib

from conftest import commit, git, lane, mkrepo


def _stack(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    return root, T, pulse


def _insert(con, now, job, sha):
    con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)",
                (job, sha, pulse_minute(now)))


def pulse_minute(now):
    from swarm.addons.unlanded import iso_minute
    return iso_minute(now - dt.timedelta(hours=8))


def test_a_branch_recorded_in_dropped_tsv_is_not_counted_as_unlanded(swarm_stack, tmp_path, monkeypatch):
    root, T, pulse = _stack(swarm_stack, tmp_path, monkeypatch)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    git(repo, "checkout", "-q", "-b", "lane/gone-swarm", "main")
    sha = commit(repo, "gone", now.timestamp() - 8 * 3600)
    git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    (root / "done" / "gone.md").write_text(f"cwd: {repo}\n")
    (root / "dropped.tsv").write_text("lane/gone-swarm\tsuperseded-by:main\tmain\n")
    con = T.connect()
    _insert(con, now, "gone", sha)
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (0, 0), got


def test_scratch_and_stage_copies_are_neither_counted_nor_unread(swarm_stack, tmp_path, monkeypatch):
    root, T, pulse = _stack(swarm_stack, tmp_path, monkeypatch)
    now = dt.datetime.now(dt.timezone.utc)
    (root / "done").mkdir()
    from swarm.core import config
    jobs = {
        "scan": str(pathlib.Path(config.site_path("local_state")) / "self-improve" / "1225-scan" / "scan" / "buspart_0.d"),
        "copy": str(tmp_path / ".sessions" / "someone" / "stage" / "kw-fd1-1225"),
    }
    for job, cwd in jobs.items():
        (root / "done" / f"{job}.md").write_text(f"cwd: {cwd}\n")
    con = T.connect()
    for i, job in enumerate(jobs):
        _insert(con, now, job, f"{i + 1:040x}")
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (0, 0), got


def test_a_repo_whose_default_branch_is_not_main_is_read(swarm_stack, tmp_path, monkeypatch):
    root, T, pulse = _stack(swarm_stack, tmp_path, monkeypatch)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    base = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "astra62-build")
    git(repo, "checkout", "-q", "-b", "lane/waiting-swarm", base)
    sha = commit(repo, "waiting", now.timestamp() - 8 * 3600)
    git(repo, "checkout", "-q", "astra62-build")
    (root / "done").mkdir()
    (root / "done" / "waiting.md").write_text(f"cwd: {repo}\n")
    con = T.connect()
    _insert(con, now, "waiting", sha)
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0), got
