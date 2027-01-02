import os
import time
from types import SimpleNamespace

from swarm.core import queue


def fake_env(tmp_path, records):
    for d in ("queue", "taken", "done"):
        (tmp_path / d).mkdir(exist_ok=True)
    calls = []
    def row_age_h(rec, now):
        hour, mins = map(int, rec[0][:-1].split(":"))
        t = time.gmtime(now)
        return ((t.tm_hour * 60 + t.tm_min - hour * 60 - mins) % 1440) / 60.0
    env = SimpleNamespace(
        ROOT=tmp_path, DRY=False,
        sw=SimpleNamespace(status_rows=lambda *_: iter(records)),
        _row_age_h=row_age_h,
        swarm=lambda *a: (calls.append(a) or (0, "dropped")) if a[0] == "drop" else (0, "queued"),
    )
    return env, calls


def test_old_failed_draft_does_not_block_refill(tmp_path):
    records = []
    env, calls = fake_env(tmp_path, records)
    p = tmp_path / "queue" / "draft-rows-test.md"
    p.write_text("fixture")
    old = time.time() - 7200
    os.utime(p, (old, old))
    records.append([time.strftime("%H:%MZ", time.gmtime(old)), "deepseek", p.stem, "fail rc=1"])
    assert env.swarm("drop", p.stem) == (0, "dropped")
    calls.clear()
    assert queue.draft_slot(env=env) == ""
    assert calls[0][:2] == ("drop", p.stem)
    for nonterminal in ("held", "start", "outage", "quota", "ok"):
        records[0][3] = nonterminal
        calls.clear()
        assert queue.draft_slot(env=env) == "active draft" and not calls
    records[0][3] = "fail rc=1"
    saved_time = records[0][0]
    records[0][0] = time.strftime("%H:%MZ", time.gmtime())
    assert queue.draft_slot(env=env) == "active draft" and not calls
    records[0][0] = saved_time
    os.utime(p, None)
    assert queue.draft_slot(env=env) == "active draft" and not calls
    os.utime(p, (old, old))
    p.rename(tmp_path / "taken" / p.name)
    assert queue.draft_slot(env=env) == "active draft" and not calls


def test_hamster_reason_is_stable_and_redacted():
    from swarm.adapters.hamster import Hamster
    a = object.__new__(Hamster)
    text = 'hamster: ask id ended failed: {"failure":{"code":"model_call_unavailable"},"text":"SECRET"}'
    assert a.failure(1, text) == "model_call_unavailable"
    assert a.failure(124, "") == "timeout"
    assert a.failure(1, "hamster: HTTP 401 on read: SECRET") == "http_401"
    assert a.failure(1, "raw SECRET") == "unclassified"
    assert a.failure(0, text) is None
