"""ssh joins its arguments into one remote shell line: the detached-job calls must survive that."""
import subprocess, threading, time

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


def test_a_second_job_of_the_same_box_user_does_not_make_the_first_look_dead(tmp_path, monkeypatch):
    """27 Dec: a job that ran the swarm's own tests on the box started one more; a restart would then have cut off the first."""
    monkeypatch.setattr(ssh, "_ssh", real_ssh); monkeypatch.setattr(ssh, "LAUNCH_WAIT", 1)
    first, second = str(tmp_path / "bg1"), str(tmp_path / "bg2")
    t = threading.Thread(target=ssh.drs, args=("job1.ab.t", "sleep 60; true"), kwargs=dict(timeout=8, bg=first)); t.start()
    assert ssh.drs("job1.ab.t", "echo '<<<two>>>'", timeout=5, bg=second) == (0, "two")
    assert ssh.bg_state("job1.ab.t", first) == "running"
    t.join(30)
    assert not t.is_alive() and ssh.bg_state("job1.ab.t", first) == "dead", "past its time limit the job is killed"


def test_a_box_that_is_silent_for_a_while_does_not_lose_its_job(tmp_path, monkeypatch):
    """27 Dec: a disk check stalled the box for 15 minutes; three lost looks ran every job on it a second time."""
    n, looks = str(tmp_path / "bg1"), []
    for ext, text in (("out", "<<<result>>>\n"), ("code", "0\n"), ("done", "")): (tmp_path / f"bg1.{ext}").write_text(text)
    def stalled(*a, **k):
        looks.append(1)
        if len(looks) < 6: raise RuntimeError("ssh box unreachable: TimeoutExpired")
        return real_ssh(*a, **k)
    monkeypatch.setattr(ssh, "_ssh", stalled); monkeypatch.setattr(ssh.time, "sleep", lambda s: None)
    assert ssh.bg_wait("job1.ab.t", n, time.time() + 60) == (0, "result")
    looks.clear(); monkeypatch.setattr(ssh, "LOST_S", -1)
    try: ssh.bg_wait("job1.ab.t", n, time.time() + 60)
    except RuntimeError: pass
    else: raise AssertionError("a box that stays silent is given up")


def test_a_cancelled_job_does_not_wait_for_a_box_that_refuses_it(tmp_path, monkeypatch):
    """A cancel gives the lease back: the box then answers with an error, or not at all."""
    monkeypatch.setattr(ssh, "_LET_GO", set()); monkeypatch.setattr(ssh.time, "sleep", lambda s: None); monkeypatch.setattr(ssh, "_LIVE", lambda: tmp_path)
    def silent(*a, **k): raise RuntimeError("ssh box unreachable: ssh exit 255")
    monkeypatch.setattr(ssh, "_jobctl", silent)   # the box never confirmed the release
    refused = lambda *a, **k: subprocess.CompletedProcess([], 1, b"", b"lease token does not hold")
    still_running = lambda *a, **k: subprocess.CompletedProcess([], 0, b"", b"")
    for answer in (silent, refused, still_running):   # the cancel comes during the first look
        monkeypatch.setattr(ssh, "_LET_GO", set())
        looks = []; monkeypatch.setattr(ssh, "_ssh", lambda *a, **k: (looks.append(1), ssh.cleanup("job1.ab.t"), answer())[2])
        try: ssh.bg_wait("job1.ab.t", "/tmp/bg1", time.time() + 600)
        except RuntimeError: pass
        else: raise AssertionError("it waited on")
        assert len(looks) == 1
    looks = []; monkeypatch.setattr(ssh, "_LET_GO", set()); monkeypatch.setattr(ssh, "LOST_S", -1)
    monkeypatch.setattr(ssh, "_ssh", lambda *a, **k: (looks.append(1), refused())[1])
    try: ssh.bg_wait("job1.ab.t", "/tmp/bg1", time.time() + 600)
    except RuntimeError: assert len(looks) == 1, "a refusal is not an answer"
