"""swarm status --brief and --history (ASKS lookup cost, 26 Dec).

Run: python3 -m pytest tests/test_status_brief_history.py -q
"""
import argparse
import os
import pathlib
import sys
import time

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _p in (str(SRC), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)



def _load(tmp_path, monkeypatch):
    from swarm import cli
    from swarm.core import history as H
    for d in ("queue", "taken", "done", "queue-parked"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(cli, "load", lambda: {"lanes": {"free": {"cap": 2}}}, raising=False)
    monkeypatch.setattr(H, "HOOKS", {
        "routing_load": lambda: {"lanes": {"free": {"cap": 2}}},
        "ready_rows": lambda root: [r.split("\t") for r in (pathlib.Path(root) / "LAND_READY.tsv").read_text().splitlines()]
        if (pathlib.Path(root) / "LAND_READY.tsv").exists() else [],
        "train_line": lambda root, n: "", "git_text": lambda *a, **k: "", "notify_load": lambda p, d: d,
    })
    return cli


def _ns(**kw):
    base = dict(ids=[], json=False, all=False, brief=False, history=None, limit=10)
    base.update(kw)
    return argparse.Namespace(**base)


def test_brief_without_ids_prints_queue_ready_stalled_counts(tmp_path, monkeypatch, capsys):
    sw = _load(tmp_path, monkeypatch)
    (tmp_path / "queue" / "old-a.md").write_text("cwd: /tmp\nlane: free\nOld.\n")
    (tmp_path / "queue" / "old-b.md").write_text("cwd: /tmp\nlane: free\nOld.\n")
    (tmp_path / "queue" / "fresh.md").write_text("cwd: /tmp\nlane: free\nFresh.\n")
    old = time.time() - 3600
    for n in ("old-a.md", "old-b.md"):
        os.utime(tmp_path / "queue" / n, (old, old))
    (tmp_path / "LAND_READY.tsv").write_text(
        "repo\tlane/a-swarm\tx\tland\t\tREADY\n"
        "repo\tlane/b-swarm\tx\tland\t\tWAIT\n")
    sw.cmd_status(_ns(brief=True))
    assert capsys.readouterr().out.strip() == "queued 3 ready 1 stalled 2"


def test_brief_with_ids_keeps_input_order_and_flags_unknown(tmp_path, monkeypatch, capsys):
    sw = _load(tmp_path, monkeypatch)
    (tmp_path / "STATUS.tsv").write_text("\n".join([
        "10:00Z\tfree\tj-1\tstart\t-",
        "10:05Z\tfree\tj-1\tok\t-",
        "10:06Z\tfree\tj-2\tqueued\t-",
        "10:07Z\tfree\tj-2\tfail rc=1\tboom",
    ]) + "\n")
    (tmp_path / "queue" / "j-q.md").write_text("cwd: /tmp\nlane: free\nWaiting.\n")
    sw.cmd_status(_ns(ids=["j-2", "nope", "j-1", "j-q"], brief=True))
    assert capsys.readouterr().out.splitlines() == [
        "j-2 fail rc=1",
        "nope unknown",
        "j-1 ok",
        "j-q queued",
    ]


def test_history_defaults_to_last_ten_matching_events_in_order(tmp_path, monkeypatch, capsys):
    sw = _load(tmp_path, monkeypatch)
    lines = []
    for i in range(12):
        lines.append(f"10:{i:02d}Z\tfree\tj-1\tstate{i}\t-")
        lines.append(f"10:{i:02d}Z\tfree\tj-2\tother{i}\t-")
    (tmp_path / "STATUS.tsv").write_text("\n".join(lines) + "\n")
    sw.cmd_status(_ns(history=r"^j-1$"))
    out = capsys.readouterr().out.splitlines()
    assert out == [f"10:{i:02d}Z\tj-1\tstate{i}" for i in range(2, 12)]

    sw.cmd_status(_ns(history=r"^j-1$", limit=2))
    assert capsys.readouterr().out.splitlines() == [
        "10:10Z\tj-1\tstate10",
        "10:11Z\tj-1\tstate11",
    ]

    sw.cmd_status(_ns(history=r"^j-2$", limit=1, all=True))
    assert capsys.readouterr().out.strip() == "10:11Z\tfree\tj-2\tother11\t-"


def test_history_keeps_repeated_transitions_and_rejects_bad_regex(tmp_path, monkeypatch, capsys):
    sw = _load(tmp_path, monkeypatch)
    (tmp_path / "STATUS.tsv").write_text(
        "10:00Z\tfree\tj-1\tstart\t-\n"
        "10:01Z\tfree\tj-1\tok\t-\n"
        "10:02Z\tfree\tj-1\tok\t-\n")
    sw.cmd_status(_ns(history=r"j-1"))
    assert [l.split("\t")[2] for l in capsys.readouterr().out.splitlines()] == ["start", "ok", "ok"]
    with pytest.raises(SystemExit) as e:
        sw.cmd_status(_ns(history="("))
    assert e.value.code == 2
