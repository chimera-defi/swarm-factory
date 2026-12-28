"""Keyed crss wakes: one paste per notice, retries, capped tries and old session tools.

Run: uv run -q pytest -q tests/test_notify_key.py"""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

import swarm.core.notify as notify          # noqa: E402
import swarm.core.notify_batch as batch     # noqa: E402

SCRIPT = r'''#!/usr/bin/env python3
import os, pathlib, sys, time
st = pathlib.Path(os.environ["FAKE_STATE"]); st.mkdir(exist_ok=True)
args = sys.argv[1:]
def log(s):
    with open(st / "log", "a") as f: f.write(s + "\n")
if args and args[0] in ("--help", "-h"):
    with open(st / "help", "a") as f: f.write("1\n")
    print("usage: tool send NAME TEXT" if (st / "nokey").exists() else "crss send NAME [--key K] TEXT")
    sys.exit(0)
if args and args[0] == "ls":
    print("[]"); sys.exit(0)
if not args or args[0] != "send": sys.exit(2)
rest, name = args[2:], args[1]
key = None
if rest and rest[0] == "--key":
    if (st / "nokey").exists():
        print("unknown option --key", file=sys.stderr); sys.exit(2)
    key, rest = rest[1], rest[2:]
text = " ".join(rest)
n = int((st / "calls").read_text()) + 1 if (st / "calls").exists() else 1
(st / "calls").write_text(str(n))
log(f"send key={key} text={text}")
mode = (st / "mode").read_text().strip() if (st / "mode").exists() else "ok"
if mode == "refuse_once" and n == 1: sys.exit(2)
if mode == "timeout_once" and n == 1: time.sleep(8); sys.exit(0)
if mode == "always_refuse": sys.exit(2)
if mode == "hang_after_paste_once" and n == 1:
    with open(st / "pasted_keys", "a") as f: f.write(f"{key}\n")
    with open(st / "pastes", "a") as f: f.write(f"{key or '-'} {text}\n")
    time.sleep(8); sys.exit(1)
if key and (st / "pasted_keys").exists() and key in (st / "pasted_keys").read_text().split():
    sys.exit(1)
if key:
    with open(st / "pasted_keys", "a") as f: f.write(f"{key}\n")
with open(st / "pastes", "a") as f: f.write(f"{key or '-'} {text}\n")
sys.exit(0)
'''


def _fake(tmp_path, monkeypatch, name="crss", mode="ok", nokey=False):
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "state"))
    p = tmp_path / name
    p.write_text(SCRIPT); p.chmod(0o755)
    if mode != "ok": (tmp_path / "state").mkdir(exist_ok=True); (tmp_path / "state" / "mode").write_text(mode)
    if nokey: (tmp_path / "state").mkdir(exist_ok=True); (tmp_path / "state" / "nokey").write_text("1")
    notify._KEY_CACHE.clear()
    return p


def _run(tmp_path, monkeypatch, mode="ok", nokey=False, name="crss", passes=1, timeout=5.0):
    crss = _fake(tmp_path, monkeypatch, name=name, mode=mode, nokey=nokey)
    posts, wakes = [], []
    cp = notify.subprocess.CompletedProcess
    def post(summary, key, **kw):
        posts.append((key, kw.get("to"))); return cp([], 0, stdout='{"message_id":"m1"}', stderr="")
    def wake(session, summary, key=None, no_bus_mirror=False):
        wakes.append(key)
        return notify.crss_send(str(crss), notify.run_notice, session, summary, timeout=timeout, no_bus_mirror=no_bus_mirror, key=key)
    done = {}
    target = [{"who": "alice", "bus_to": None, "live_s": "alice-1221"}]
    for _ in range(passes):
        notify.deliver("swarm job j1 fail", batch.safe_key("job", "j1", 100), target, done, 10.0, post=post, wake=wake)
    def lines(p):
        return p.read_text().splitlines() if p.exists() else []
    st = tmp_path / "state"
    return {"pastes": lines(st / "pastes"), "posts": posts, "wakes": wakes, "log": lines(st / "log"),
            "help": lines(st / "help"), "done": done}


def test_a_wake_killed_after_the_paste_then_retried_pastes_once(tmp_path, monkeypatch):
    r = _run(tmp_path, monkeypatch, mode="hang_after_paste_once", passes=5, timeout=2.0)   # long enough to start and paste on a loaded box
    assert len(r["pastes"]) == 1, r
    assert len(r["posts"]) == 1 and r["posts"][0][0] == r["wakes"][0], r


def test_a_refused_wake_is_retried_with_the_same_key_and_pastes_once(tmp_path, monkeypatch):
    r = _run(tmp_path, monkeypatch, mode="refuse_once", passes=2)
    assert len(r["pastes"]) == 1 and len(r["wakes"]) == 2, r
    assert len(set(r["wakes"])) == 1 and r["posts"] == [], r


def test_a_timeout_before_the_paste_is_retried_and_pastes_once(tmp_path, monkeypatch):
    r = _run(tmp_path, monkeypatch, mode="timeout_once", passes=2, timeout=2.0)
    assert len(r["pastes"]) == 1 and len(r["wakes"]) == 2 and len(set(r["wakes"])) == 1, r
    assert r["done"]["alice"]["wake"] is True, r


def test_tries_run_out_and_one_mailbox_post_is_made_with_the_same_key(tmp_path, monkeypatch):
    r = _run(tmp_path, monkeypatch, mode="always_refuse", passes=6)
    assert r["pastes"] == [] and len(r["posts"]) == 1, r
    assert len(r["wakes"]) == notify.MAX_WAKE_TRIES, r
    assert r["posts"][0][0] == r["wakes"][0] == r["posts"][0][0], r


def test_two_results_of_one_job_use_two_keys_and_paste_twice(tmp_path, monkeypatch):
    crss = _fake(tmp_path, monkeypatch)
    seen, keys = [], []
    def send(text, key, targets, done, now):
        keys.append(key)
        return notify.deliver(text, key, targets, done, now, post=lambda *a, **k: True,
                              wake=lambda s, m, key=None, **k: notify.crss_send(str(crss), notify.run_notice, s, m, timeout=5.0, key=key))
    tgt = {"who": "alice", "bus_to": None, "live_s": "alice-1221"}
    for ended in (100, 200):
        held = {}
        batch.add(held, "j1", "j1", {"verdict": "fail rc=1"}, tgt, {}, ended, "", "fail")
        batch.flush(tmp_path, held, ended + 1, room=25, send=send, mark=lambda items, done: seen.extend(items),
                    line=lambda base, info: f"{base} fail", mailbox_of=lambda n: n, by_of=lambda t: None, posted=[], failed=[])
    assert len(keys) == 2 and keys[0] != keys[1], keys
    pastes = (tmp_path / "state" / "pastes").read_text().splitlines()
    assert len(pastes) == 2, pastes


def test_a_session_tool_without_key_still_gets_the_message_and_is_checked_once(tmp_path, monkeypatch):
    r = _run(tmp_path, monkeypatch, name="mytool", nokey=True, passes=1)
    assert len(r["pastes"]) == 1, r
    assert all("key=None" in line for line in r["log"] if line.startswith("send")), r["log"]
    assert len(r["help"]) == 1, "the capability check is cached"
    notify._KEY_CACHE.clear()
