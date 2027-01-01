"""A swallowed Enter must not leave a notice unsent: UNVERIFIED with the text still in the input box is retried."""
import os
import pathlib
import subprocess
import sys

import pytest

import swarm.core.notify as notify


def messenger(tmp_path, after):
    """A fake crss that records the pasted message, then behaves as `after` says."""
    log, exe = tmp_path / "pasted", tmp_path / "fake-messenger"
    exe.write_text(f"#!{sys.executable}\nimport sys, time\nif sys.argv[1] == 'send': open({str(log)!r}, 'a').write(sys.argv[3] + chr(10))\n{after}\n")
    exe.chmod(0o755)
    return str(exe), log


@pytest.mark.parametrize("after", [
    "time.sleep(1.5); print('delivered')",   # loaded host: slower than the other bus/crss calls may be
    "print('UNVERIFIED: status stayed idle'); sys.exit(1)",   # pasted and Enter pressed, confirmation not seen in time
])
def test_a_pasted_notice_is_sent_once(tmp_path, monkeypatch, after):
    exe, log = messenger(tmp_path, after)
    monkeypatch.setattr(notify, "CRSS", exe)
    monkeypatch.setattr(notify, "CALL_TIMEOUT_S", 0.5)
    done, target = {}, [{"who": "alice", "bus_to": None, "live_s": "alice"}]
    for now in (1, 2):   # the push and the next tick
        notify._deliver("swarm job x ok", "x", target, done, now)
    assert log.read_text().splitlines() == ["swarm job x ok"]


@pytest.mark.parametrize("after", ["sys.exit(1)", "sys.exit(2)"])
def test_an_undelivered_notice_is_retried(tmp_path, monkeypatch, after):
    exe, log = messenger(tmp_path, after)
    monkeypatch.setattr(notify, "CRSS", exe)
    done, target = {}, [{"who": "alice", "bus_to": None, "live_s": "alice"}]
    for now in (1, 2):
        assert not notify._deliver("swarm job x ok", "x", target, done, now)
    assert len(log.read_text().splitlines()) == 2


def pane_messenger(tmp_path, pane):
    """A fake crss: send records the message and reads UNVERIFIED, peek shows `pane` ({msg} is the last message sent)."""
    log = tmp_path / "pasted"
    return messenger(tmp_path, f"""if sys.argv[1] == 'peek': print({pane!r}.replace('{{msg}}', open({str(log)!r}).read().splitlines()[0]))
else: print('UNVERIFIED: status stayed idle'); sys.exit(1)""")


@pytest.mark.parametrize("pane, sends, delivered", [
    ("❯ old prompt\n❯ {msg}\n────", 2, False),   # swallowed Enter: send again, which only presses Enter
    ("❯ {msg}\nworking\n❯\xa0\x1b[2msuggestion\x1b[0m\n────", 1, True),   # submitted: the box is empty
])
def test_unverified_is_sent_again_only_while_the_box_still_holds_it(tmp_path, monkeypatch, pane, sends, delivered):
    exe, log = pane_messenger(tmp_path, pane)
    monkeypatch.setattr(notify, "CRSS", exe)
    done, target = {}, [{"who": "alice", "bus_to": None, "live_s": "alice"}]
    for now in (1, 2):
        if not notify.sent(target[0], done.get("alice", {})): notify._deliver("swarm job x ok", "x", target, done, now)
    assert len(log.read_text().splitlines()) == sends
    assert bool(done["alice"].get("wake")) is delivered


def test_unverified_acks_the_bus_row_so_the_watcher_does_not_wake_again(tmp_path, monkeypatch):
    exe, _ = pane_messenger(tmp_path, "❯\n────")
    acked, done = [], {}
    monkeypatch.setattr(notify, "CRSS", exe)
    monkeypatch.setattr(notify, "POST", lambda *a, **k: {"message_id": "m1"})
    monkeypatch.setattr(notify, "ack_bus", lambda *a: acked.append(a))
    assert notify._deliver("swarm job x ok", "x", [{"who": "a", "bus_to": "a", "live_s": "a"}], done, 1)
    assert done["a"]["wake"] and acked == [("m1", "a")]


def test_send_timeout_outlasts_the_paste_lock_wait():
    assert notify.SEND_TIMEOUT_S > 60 + 10   # `crss send`: lock wait, then the watch for the turn


def test_a_background_push_finishes_before_the_process_exits(tmp_path):
    saved = tmp_path / "saved"
    code = """import pathlib, sys, time
import swarm.core.notify as n
n.ROOT = pathlib.Path(sys.argv[1])
n._completion_push = lambda *a: (time.sleep(1), pathlib.Path(sys.argv[2]).write_text('x'))
n.completion_push(background=True)"""
    env = {**os.environ, "PYTHONPATH": str(pathlib.Path(notify.__file__).parents[2])}
    subprocess.run([sys.executable, "-c", code, str(tmp_path), str(saved)], env=env, check=True, timeout=60)
    assert saved.exists()
