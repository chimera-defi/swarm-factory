"""A finished-job notice is delivered once: an unverified wake never repeats the paste."""
import time


import swarm.core.notify as notify


def _push(tmp_path, monkeypatch, runner, tid="demo-job", submitter="mux_live-1", brief="cwd: /w/repo\nlane: free\nDo the work.\n", live=("live-1",)):
    import json, sqlite3, types
    from swarm.core import history
    (tmp_path / "owners.json").write_text(json.dumps({"mailboxes": []}))
    monkeypatch.setattr(notify, "REGISTRY", tmp_path / "owners.json")
    monkeypatch.setattr(notify, "_cache", (None, None))
    monkeypatch.setattr(notify, "_live_cache", (0.0, None, None))
    for d in ("queue", "taken", "done"): (tmp_path / d).mkdir()
    ts = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(time.time() - 60))
    (tmp_path / "STATUS.tsv").write_text(f"{ts}\tfree\t{tid}\tfail rc=1\tcommits=1 sha=abc\t2s\t{tid}.free.log\n")
    (tmp_path / "done" / f"{tid}.md").write_text(brief)
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE job_submitters (id TEXT PRIMARY KEY, submitter TEXT, brief_id TEXT)")
    con.execute("INSERT INTO job_submitters VALUES (?,?,?)", (f"{tid}|free|{ts}", submitter, tid))
    con.commit(); con.close()
    wakes = []
    cp = notify.subprocess.CompletedProcess

    def fake(cmd, **kw):
        out = runner(cmd, wakes)
        if out is not None: return out
        return cp(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(notify, "run_notice", fake)
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: set(live))
    monkeypatch.setattr(notify, "live_sessions", lambda ttl=30: frozenset(live))
    monkeypatch.setattr(notify, "CRSS", "crss")
    monkeypatch.setattr(notify, "_KEY_CACHE", {})
    monkeypatch.setattr(notify, "POST", lambda summary, key, **kw: True)
    monkeypatch.setattr(notify, "HOOKS", {
        "history": history,
        "campaign": types.SimpleNamespace(brief_campaign=lambda tid, root: None, scan=lambda root: ({}, {}), pending=lambda *a: [], members=lambda cid, *a: []),
        "land_ready": types.SimpleNamespace(verdict=lambda *a, **k: ""),
        "nudge": types.SimpleNamespace(_LIVE=[None], CRSS="", wake_failures=lambda *a, **k: ""),
        "landed_info": lambda tid, cells: {"verdict": cells[3], "lane": cells[1], "branch": "lane/demo-job-swarm", "detail": cells[4], "sha": "abc", "commits": "1"},
        "note": lambda *a: None,
        "db_path": lambda root: db,
    })
    monkeypatch.setattr(notify, "ROOT", tmp_path)
    notify.completion_push(now=time.time())
    return wakes


def test_an_unverified_wake_never_repeats_the_paste(tmp_path, monkeypatch):
    """crss send exit 1 UNVERIFIED: pasted and Enter sent, only the confirmation was slow."""
    def runner(cmd, wakes):
        if cmd[1:3] == ["send", "live-1"]:
            wakes.append(cmd[-1]); return notify.subprocess.CompletedProcess(cmd, 1, stdout="UNVERIFIED: status stayed idle", stderr="")
        return None
    wakes = _push(tmp_path, monkeypatch, runner)
    assert len(wakes) == 1, wakes
    notify.completion_push(now=time.time())   # the retry tick: same notice, no new job
    notify.completion_push(now=time.time())
    assert len(wakes) == 1, wakes


def test_a_refused_wake_is_still_retried(tmp_path, monkeypatch):
    def runner(cmd, wakes):
        if cmd[1:3] == ["send", "live-1"]:
            wakes.append(cmd[-1])
            rc = 2 if len(wakes) == 1 else 0
            return notify.subprocess.CompletedProcess(cmd, rc, stdout="", stderr="refused")
        return None
    wakes = _push(tmp_path, monkeypatch, runner)
    notify.completion_push(now=time.time())
    assert len(wakes) == 2 and wakes[0] == wakes[1], wakes
