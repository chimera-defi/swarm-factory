import time
import types
from swarm.core import state as core_state

LOAD_OK = "0.10 0.20 0.30 1/10 1\n@@C@@\n2\n@@D@@\n/dev/x 1000 500 400 50% /\n@@M@@\n1024\n"

def fake(rc=0, out=LOAD_OK):
    return types.SimpleNamespace(returncode=rc, stdout=out)

def run(st, runner, sent, age=None):
    if age: st["notified"] = {}          # a fresh window: the 12 h notify gap has elapsed
    def notify(s, cause, text):
        n = s.setdefault("notified", {})
        now = time.time()
        if now - n.get(cause, 0) < 43200: return False
        n[cause] = now; sent.append(text); return True
    env = types.SimpleNamespace(DRY=False, NOTIFY_GAP_S=43200, notify_once=notify, run=lambda *a, **k: (0, ""))
    core_state.boxload_alarm(st, env=env, runner=lambda a: runner)
    st.pop("boxload_at", None)
    return sent

def test_boxload_healthy_never_alarms():
    st, sent = {}, []
    run(st, fake(), sent)
    assert st["boxload_unreach"] == 0 and not sent

def test_boxload_load_over_cores_alarms():
    out = LOAD_OK.replace("0.30", "9.9")
    st, sent = {}, []
    run(st, fake(out=out), sent)
    assert sent and "15-min load 9.90 over cores 2 x1.5" in sent[0]

def test_boxload_disk_under_10pct_alarms():
    out = LOAD_OK.replace("50%", "96%")
    st, sent = {}, []
    run(st, fake(out=out), sent)
    assert sent and "disk 4% free" in sent[0]

def test_boxload_unreachable_twice_running_alarms():
    st, sent = {}, []
    run(st, fake(rc=255, out=""), sent)
    run(st, fake(rc=255, out=""), sent)
    assert sent and "unreachable 2 runs in a row" in sent[0] and st["boxload_unreach"] == 2
    run(st, fake(rc=255, out=""), sent)
    assert len(sent) == 1 and st["boxload_unreach"] == 3

def test_boxload_alarm_gap_and_recovery():
    st, sent = {}, []
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9")), sent)
    assert len(sent) == 1
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9")), sent)
    assert len(sent) == 1            # inside the notify gap: no second alarm
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9")), sent, age=50000)
    assert len(sent) == 2            # gap elapsed: one alarm again
    run(st, fake(rc=255, out=""), sent, age=50000)
    run(st, fake(rc=255, out=""), sent, age=50000)
    assert len(sent) == 3 and "unreachable 2 runs in a row" in sent[-1]
    run(st, fake(), sent, age=50000)
    assert st["boxload_unreach"] == 0 and len(sent) == 3

def test_boxload_disk_alarm_not_silenced_by_load_alarm_gap():
    st, sent = {}, []
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9")), sent)
    assert len(sent) == 1 and "disk" not in sent[0]
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9").replace("50%", "96%")), sent)
    assert len(sent) == 2 and "15-min load" in sent[0] and "disk 4% free" in sent[1]
    run(st, fake(out=LOAD_OK.replace("0.30", "9.9").replace("50%", "96%")), sent)
    assert len(sent) == 2

def test_boxload_asks_the_configured_box_and_is_off_without_one(monkeypatch):
    seen, sent = [], []
    env = types.SimpleNamespace(DRY=False, notify_once=lambda s, c, t: sent.append(t))
    site = {"box_host": "", "box_key": ""}
    monkeypatch.setattr(core_state._config, "site", lambda k: site[k])
    monkeypatch.setattr(core_state.subprocess, "run", lambda a, **k: seen.append(a) or fake())
    for _ in range(2): core_state.boxload_alarm({"boxload_unreach": 5}, env=env)
    assert not seen and not sent
    site.update(box_host="ops@192.0.2.7", box_key="/k")
    core_state.boxload_alarm({}, env=env)
    assert "ops@192.0.2.7" in seen[0] and "/k" in seen[0]

def test_boxload_failed_read_does_not_freeze_the_seen_reading():
    st, sent = {}, []
    def notify(s, cause, text):
        n = s.setdefault("notified", {})
        now = time.time()
        if now - n.get(cause, 0) < 43200: return False
        n[cause] = now; sent.append(text); return True
    env = types.SimpleNamespace(DRY=False, NOTIFY_GAP_S=43200, notify_once=notify, run=lambda *a, **k: (0, ""))
    # a failed read must not refresh boxload_at: the next tick retries instead of leaving boxload_seen stale
    core_state.boxload_alarm(st, env=env, runner=lambda a: fake(rc=255, out=""))
    assert st.get("boxload_seen") is None and "boxload_at" not in st
    core_state.boxload_alarm(st, env=env, runner=lambda a: fake())
    assert "load15" in st["boxload_seen"], st   # a successful read right after a failure refreshes the reading


def test_the_reading_is_retaken_on_every_half_hour_tick():
    # swarm-tick runs the ops loop every 30 min: a reading 31 min old must be refreshed, not left to go 60 min stale
    st = {"boxload_at": time.time() - 1860, "boxload_seen": {"at": time.time() - 1860, "load15": 0.3, "cores": 2, "disk_used": 50.0, "mem": 1024}}
    env = types.SimpleNamespace(DRY=False, NOTIFY_GAP_S=43200, notify_once=lambda s, c, t: True)
    core_state.boxload_alarm(st, env=env, runner=lambda a: fake())
    assert "reading 0 min old" in core_state.boxload_line(st), core_state.boxload_line(st)

def test_boxload_alarm_also_messages_the_coordinator_session(monkeypatch):
    calls, sent = [], []
    env = types.SimpleNamespace(DRY=False, NOTIFY_GAP_S=43200, notify_once=lambda s, c, t: sent.append(t) or True,
                                run=lambda *a, **k: calls.append(a) or (0, ""))
    monkeypatch.setattr(core_state._config, "site", lambda k: {"box_host": "ops@192.0.2.7", "box_key": ""}[k])
    monkeypatch.setattr(core_state._config, "role", lambda k: "coord-1" if k == "coordinator" else "")
    monkeypatch.setattr(core_state._settings, "session_cli", lambda: "/bin/crss-test")
    core_state.boxload_alarm({}, env=env, runner=lambda a: fake(out=LOAD_OK.replace("50%", "96%")))
    assert sent and calls == [("/bin/crss-test", "send", "coord-1", sent[0])]

def test_boxload_line_shows_the_last_reading_without_ssh(monkeypatch):
    monkeypatch.setattr(core_state._config, "site", lambda k: "ops@192.0.2.7")
    st = {}
    assert core_state.boxload_line(st) == "job server: no reading yet"
    run(st, fake(), [])
    line = core_state.boxload_line(st, now=st["boxload_seen"]["at"] + 600)
    assert line == "job server: disk 50% free, load15 0.30 on 2 cores, mem 1024 MB free; reading 10 min old"
    monkeypatch.setattr(core_state._config, "site", lambda k: "")
    assert core_state.boxload_line({}) == ""
