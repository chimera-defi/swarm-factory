import datetime as dt

from conftest import commit, git, lane, mkrepo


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
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0)
