"""ASKS 953: a repeat bounce of the same base id and reason stops waking the submitter; an unchanged bounced brief is not continued."""
import pathlib
import time

import pytest

from conftest import lane
from swarm.core import config as core_config


def _audit():
    from swarm.core.config import site
    return site("audit")


def test_a_repeat_bounce_goes_to_the_audit_mailbox_not_the_submitter(tmp_path, monkeypatch):
    import importlib.machinery
    import importlib.util
    import swarm.core.notify as notify
    loader = importlib.machinery.SourceFileLoader("swarm_flat953", str(pathlib.Path(__file__).resolve().parents[1] / "src/swarm/cli.py"))
    flat = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_flat953", loader))
    loader.exec_module(flat)
    (tmp_path / "queue").mkdir()
    monkeypatch.setattr(flat, "submitter_for", lambda tid, text="": "alice")
    monkeypatch.setattr(flat, "brief_note", lambda *a, **k: None)
    monkeypatch.setattr(notify, "mailboxes", lambda: {"alice", _audit()})
    posts = []
    post = lambda summary, key, **kw: posts.append(kw["to"])
    for env_name in (*notify.SESSION_ENVS, "TMUX"): monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("CRSS_SESSION", raising=False)

    flat.bounce("rv-X", ["cwd missing"], "x", root=tmp_path, post=post)   # first bounce: the submitter
    assert posts == ["alice"], posts

    (tmp_path / "BRIEFS.tsv").write_text(
        time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()) + "\tbounced\trv-X\tswarm brief rv-X bounced (cwd_missing): cwd missing -- fix: point cwd: at an absolute directory that exists\n")
    flat.bounce("rv-X-cont", ["cwd missing"], "x", root=tmp_path, post=post)   # same base, same reason: audit, never the submitter again
    flat.bounce("rv-X-retry", ["cwd missing"], "x", root=tmp_path, post=post)
    assert posts[1:] == [_audit(), _audit()], posts


def test_a_repeat_bounce_of_another_reason_still_reaches_the_submitter(tmp_path, monkeypatch):
    import importlib.machinery
    import importlib.util
    import swarm.core.notify as notify
    loader = importlib.machinery.SourceFileLoader("swarm_flat953b", str(pathlib.Path(__file__).resolve().parents[1] / "src/swarm/cli.py"))
    flat = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_flat953b", loader))
    loader.exec_module(flat)
    (tmp_path / "queue").mkdir()
    monkeypatch.setattr(flat, "submitter_for", lambda tid, text="": "alice")
    monkeypatch.setattr(flat, "brief_note", lambda *a, **k: None)
    monkeypatch.setattr(notify, "mailboxes", lambda: {"alice", _audit()})
    posts = []
    post = lambda summary, key, **kw: posts.append(kw["to"])
    for env_name in (*notify.SESSION_ENVS, "TMUX"): monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("CRSS_SESSION", raising=False)
    (tmp_path / "BRIEFS.tsv").write_text(
        time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()) + "\tbounced\trv-X\tswarm brief rv-X bounced (cwd_missing): cwd missing -- fix: point cwd\n")
    flat.bounce("rv-X-cont", ["empty task"], "x", root=tmp_path, post=post)
    assert posts == ["alice"], posts


def test_brief_bounces_repeat_of_the_same_base_and_reason_goes_to_audit(tmp_path):
    import sqlite3
    import types
    from swarm.core import state as S
    db = tmp_path / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE failures (brief_id TEXT, submitter TEXT, blame TEXT, cause TEXT, detail TEXT, ts TEXT, brief_head TEXT)")
    now = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime())
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)", ("b9", "alice", "brief", "cwd_missing", "cwd is not a directory: /nope", now, "cwd: /nope"))
    con.execute("INSERT INTO failures VALUES (?,?,?,?,?,?,?)", ("b9-cont", "alice", "brief", "cwd_missing", "cwd is not a directory: /nope", now, "cwd: /nope"))
    con.commit()
    con.close()
    (tmp_path / "BRIEFS.tsv").write_text(
        time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()) + "\tbounced\tb9-retry\tswarm brief b9-retry bounced (cwd_missing): x -- fix: y\n")
    posts, notes = [], []
    from swarm.core import brief as B
    env = types.SimpleNamespace(
        ROOT=tmp_path,
        tele=lambda: types.SimpleNamespace(connect=lambda ro=True: sqlite3.connect(db)),
        brief_reason=B,
        BRIEF_FIX={},
        recipient=types.SimpleNamespace(resolve=lambda sub, text, fallback: sub or fallback),
        done_push=types.SimpleNamespace(brief_text_of=lambda bid: ""),
        post=lambda st, to, text, key=None: posts.append((to, text, key)) or True,
        sw=types.SimpleNamespace(brief_note=lambda kind, bid, text, root=None: notes.append((kind, bid, text))),
    )
    st = {}
    S.brief_bounces(st, env=env)
    assert posts and all(to == _audit() for to, _, _ in posts), posts


def test_requeue_needs_skips_an_unchanged_bounced_brief(swarm_stack):
    from swarm import ops_loop  # noqa: F401  (wires the requeue hooks)
    from swarm.core import requeue as rq
    stack = swarm_stack({"laneA": lane(), "laneB": lane()})
    root = stack.root
    conf = {"lanes": {"laneA": {"cap": 2}, "laneB": {"cap": 2}}, "kinds": {"build": ["laneA", "laneB"]}}
    (root / "queue-parked").mkdir(exist_ok=True)
    broken = f"cwd: {root}\nlane: laneA\nempty\n"
    (root / "queue-parked" / "p.md").write_text(broken)
    row = {"brief": "p", "job": "p", "lane": "laneA", "class": "bounced", "disposition": "needs-requeue"}
    out = rq.requeue_needs([row], root=root, conf=conf, dry=True)
    assert out and out[0][1] == "unchanged" and "not requeued" in out[0][2], out


def test_requeue_needs_continues_a_bounced_brief_whose_cwd_repair_changed_it(swarm_stack, monkeypatch):
    from swarm import ops_loop  # noqa: F401
    from swarm.core import requeue as rq
    from swarm.core import brief as brief_mod
    stack = swarm_stack({"laneA": lane(), "laneB": lane()})
    root = stack.root
    conf = {"lanes": {"laneA": {"cap": 2}, "laneB": {"cap": 2}}, "kinds": {"build": ["laneA", "laneB"]}}
    (root / "queue-parked").mkdir(exist_ok=True)
    (root / "queue-parked" / "p.md").write_text(f"cwd: /gone\nlane: laneA\nempty\n")
    monkeypatch.setattr(brief_mod, "repair_cwd", lambda text, tid="", conf=None: text.replace("/gone", str(root)))
    row = {"brief": "p", "job": "p", "lane": "laneA", "class": "bounced", "disposition": "needs-requeue"}
    out = rq.requeue_needs([row], root=root, conf=conf, dry=True)
    assert out and out[0][1] in ("dry", "queued"), out
