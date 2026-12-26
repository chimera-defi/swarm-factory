"""ASKS 868 fix 2: a test-runner raise is recorded beside the host's verdict."""
import subprocess


def _repo(tmp_path, monkeypatch):
    for k, v in dict(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t").items(): monkeypatch.setenv(k, v)
    r = tmp_path / "repo"; r.mkdir()
    subprocess.run(["git", "-C", str(r), "init", "-q", "-b", "main"], check=True)
    return r


def test_run_tests_records_a_runner_raise_beside_the_host_verdict(tmp_path, monkeypatch, capsys):
    from swarm.core.landing import testrun

    wt = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(testrun, "_ssh_test_enabled", lambda w: False)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(testrun.shutil, "which", lambda name: None)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_: (host.append(cmd), (False, "host fail"))[1])
    def boom(cmd, wt_):
        raise RuntimeError("sandbox pool full\nlease lost")
    monkeypatch.setattr(testrun, "_run_tests_sandbox", boom)
    ok, tail = testrun._run_tests("cmd", wt)
    assert ok is False
    assert "host fail (host)" in tail
    assert "sandbox runner failed: RuntimeError: sandbox pool full" in tail and "lease lost" not in tail
    assert host == ["cmd"]
    host.clear()
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_: (host.append(cmd), (True, "host pass"))[1])
    assert testrun._run_tests("cmd", wt) == (True, "host pass") and host == ["cmd"]   # fall back as now
    assert capsys.readouterr().out.count("sandbox runner failed: RuntimeError: sandbox pool full") == 2   # said on a host pass too


def test_run_tests_runner_none_tail_keeps_today_behavior(tmp_path, monkeypatch):
    from swarm.core.landing import testrun

    wt = _repo(tmp_path, monkeypatch)
    monkeypatch.setattr(testrun, "_ssh_test_enabled", lambda w: False)
    monkeypatch.setattr(testrun, "_sandbox_enabled", lambda: True)
    monkeypatch.setattr(testrun.shutil, "which", lambda name: None)
    host = []
    monkeypatch.setattr(testrun, "_run_tests_host", lambda cmd, wt_: host.append(cmd) or (True, "never"))
    monkeypatch.setattr(testrun, "_run_tests_sandbox", lambda cmd, wt_: (None, "box test no progress for 1200 s (not tested)"))
    assert testrun._run_tests("cmd", wt) == (None, "box test no progress for 1200 s (not tested)")
    assert not host
