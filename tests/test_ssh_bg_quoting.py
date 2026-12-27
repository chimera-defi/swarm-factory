"""ssh joins its arguments into one remote shell line: the detached-job calls must survive that."""
import subprocess, time

from swarm.boxes import ssh


def real_ssh(did, argv, what, data=None, timeout=120):
    return subprocess.run(["bash", "-c", " ".join(argv)], input=data, capture_output=True, timeout=timeout)


def test_a_finished_detached_job_is_seen_over_ssh(tmp_path, monkeypatch):
    monkeypatch.setattr(ssh, "_ssh", real_ssh)
    n = str(tmp_path / "bg1")
    for ext, text in (("sh", ""), ("out", "work\n<<<result>>>\n"), ("code", "3\n"), ("done", "")):
        (tmp_path / f"bg1.{ext}").write_text(text)
    assert ssh.bg_state("job1.ab.t", n) == "done"
    assert ssh.bg_wait("job1.ab.t", n, time.time() + 5) == (3, "result")
