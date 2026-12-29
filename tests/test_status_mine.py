"""swarm status --mine lists the caller's own queued, running and done jobs: id, state, lane, age."""
import time

from swarm import cli


def test_status_mine_lists_only_the_callers_jobs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setenv("BUS_SENDER", "desk-a")
    monkeypatch.delenv("CRSS_SESSION", raising=False); monkeypatch.delenv("CRSS_SESSION_NAME", raising=False)
    for d in ("queue", "taken", "done", "live"):
        (tmp_path / d).mkdir()
    (tmp_path / "queue" / "mine-q.md").write_text("cwd: /x\nlane: free\nby: tool:desk-a\n\nDo it.\n")
    (tmp_path / "taken" / "mine-r.md").write_text("cwd: /x\nlane: dev\nby: desk-a\n\nDo it.\n")
    (tmp_path / "taken" / "other-r.md").write_text("cwd: /x\nlane: dev\nby: desk-b\n\nDo it.\n")
    (tmp_path / "done" / "mine-d.md").write_text("cwd: /x\nlane: free\nby: desk-a\n\nDo it.\n")
    now = time.time()
    (tmp_path / "live" / "mine-r.start").write_text(str(now - 180))
    for name in ("mine-q.md", "other-r.md"):
        p = tmp_path / ("queue" if "q" in name else "taken") / name; p.touch()
    monkeypatch.setattr("sys.argv", ["swarm", "status", "--mine"])
    cli.main()
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "id\tstate\tlane\tage"
    got = {l.split("\t")[0]: l.split("\t")[1:] for l in lines[1:]}
    assert set(got) == {"mine-q", "mine-r", "mine-d"}
    assert got["mine-q"][:2] == ["queued", "free"]
    assert got["mine-r"][:2] == ["running", "dev"]
    assert got["mine-r"][2].endswith("m") and int(got["mine-r"][2][:-1]) >= 2


def test_status_mine_without_a_caller_names_the_env(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    for k in ("BUS_SENDER", "CRSS_SESSION", "CRSS_SESSION_NAME"): monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("sys.argv", ["swarm", "status", "--mine"])
    try: cli.main()
    except SystemExit as e: assert e.code == 2
    else: raise AssertionError("expected failure")
    err = capsys.readouterr().err
    assert "BUS_SENDER" in err and "CRSS_SESSION" in err
