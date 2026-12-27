"""Bus posts that wake a session only when there is something new for it to do."""
import importlib.machinery
import importlib.util
import pathlib
import types

import swarm.core.queue as queue
import swarm.core.notify as notify
from swarm.core import settings

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_reconcile_names_only_new_rows_and_gathers_them(tmp_path, monkeypatch):
    rows, posts, clock = ["1"], [], [1_800_000_000.0]
    monkeypatch.setattr(queue.time, "time", lambda: clock[0])
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setattr(queue._config, "site", lambda key: "coordinator" if key == "coordinator" else "")
    monkeypatch.setattr(queue._config, "site_path", lambda key: None)
    env = types.SimpleNamespace(ROOT=tmp_path, LEDGER=tmp_path, landed_file=lambda root: root / "landed.txt", read=lambda p: "",
                                open_rows=lambda: [(r, "", "", "open") for r in rows], said_done=lambda tid: (0, "lane", tid),
                                fold_duplicates=lambda: [], put=lambda name, text: (tmp_path / name).write_text(text), post=lambda st, to, text, **kw: posts.append(text) or True)
    st = {}
    queue.reconcile(st, env=env)
    clock[0] += 23 * 3600
    rows.append("2")
    queue.reconcile(st, env=env)
    assert len(posts) == 1, "a new row inside the gap waits"
    assert "| 2 |" in (tmp_path / "ASKS_PROPOSALS.md").read_text()
    clock[0] += 3600
    queue.reconcile(st, env=env)
    queue.reconcile(st, env=env)
    assert len(posts) == 2 and "rows 2:" in posts[1], posts
    rows.clear()   # closed by someone else: they know
    queue.reconcile(st, env=env)
    clock[0] += 86400
    rows.append("1")
    queue.reconcile(st, env=env)
    assert len(posts) == 2 and st["proposed"] == ["1", "2"]


def test_a_refused_add_is_not_echoed_to_the_session_that_ran_it(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("swarm_flat", str(ROOT / "src/swarm/cli.py"))
    flat = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_flat", loader))
    loader.exec_module(flat)
    (tmp_path / "queue").mkdir()
    monkeypatch.setattr(flat, "submitter_for", lambda tid, text="": "alice")
    monkeypatch.setattr(flat, "brief_note", lambda *a, **k: None)
    monkeypatch.setattr(notify, "mailboxes", lambda: {"alice", "bob"})
    posts = []
    post = lambda summary, key, **kw: posts.append(kw["to"])
    for env_name in (*notify.SESSION_ENVS, "TMUX"): monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("CRSS_SESSION", "alice")
    flat.bounce("t1", ["first two lines"], "x", root=tmp_path, post=post)
    assert posts == [] and (tmp_path / "queue-rejected" / "t1.md").exists()
    monkeypatch.delenv("CRSS_SESSION")
    flat.bounce("t2", ["first two lines"], "x", root=tmp_path, post=post)
    assert posts == ["alice"], "a script or another session still gets the line"
    monkeypatch.setenv("BUS_SENDER", "alice")   # systemd units set it; their stderr goes to the journal
    flat.bounce("t3", ["first two lines"], "x", root=tmp_path, post=post)
    assert posts == ["alice", "alice"]


def test_a_watch_stays_silent_where_the_completion_push_already_tells_that_session(tmp_path, monkeypatch):
    import json
    import swarm.core.state as state
    (tmp_path / "notify.json").write_text(json.dumps({"watch": [{"prefix": "w-", "to": "alice", "sender": "swarm"}, {"prefix": "rv-", "to": "alice", "sender": "swarm"}], "seen": {}}))
    monkeypatch.setattr(notify, "mailboxes", lambda: {"alice", "bob"})
    posts = []
    asker = {"w-1": "alice", "w-2": "bob", "rv-w-3": "alice"}
    env = types.SimpleNamespace(ROOT=tmp_path, DRY=False, jload=lambda p, d: json.loads(p.read_text()), jsave=lambda p, data: p.write_text(json.dumps(data)),
                                status_file=lambda root: root / "STATUS.tsv", sr=types.SimpleNamespace(raw_cells=lambda p: [["t", "free", t, "ok", "-"] for t in asker]),
                                _landed_info=lambda tid, cells: {"id": tid, "lane": "free", "verdict": "ok", "detail": "-", "branch": ""},
                                done_push=types.SimpleNamespace(asker_of=lambda tid, base: asker[tid], _base=lambda tid: tid),
                                recipient=types.SimpleNamespace(post_bus=lambda text, key, **kw: posts.append(text) or True, resolve=lambda who, text, fallback: who, mailbox_of=notify.mailbox_of))
    state.landed_notify({}, env=env)
    said = "\n".join(posts)
    assert "w-2" in said and "w-1" not in said, posts
    assert "rv-w-3" in said, "the completion push skips a review whose build is listed, so the watch must still say it"
