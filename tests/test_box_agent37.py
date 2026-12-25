"""Agent37 box provider: fake API only, and the moved warm pool."""
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from swarm.boxes import agent37


@pytest.fixture
def iso(monkeypatch, tmp_path):
    for name, value in (
        ("_KEY", "k"), ("HALT", [""]), ("REFUSED", {"why": "", "until": 0.0, "wait": 0.0}),
        ("_bal", {"at": 0, "usd": 1.0}), ("LIVE", set()), ("SECRET", set()), ("ACTIVE", {}),
        ("POOL", []), ("USES", {}), ("BORN", {}), ("BTYPE", {}), ("REPOS", {}), ("TAINT", set()),
        ("_gone", set()), ("_sweep_sched", {"misses": 0, "next": 0.0, "failed": []}),
        ("HERE", tmp_path), ("_BOXES", tmp_path / ".a37_boxes.json"),
        ("cfg", lambda k: agent37.DEFAULTS[k]),
    ):
        monkeypatch.setattr(agent37, name, value)
    return tmp_path


def test_warm_pool_take_release_drain_and_purge(iso, monkeypatch):
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: (0, "<<<ok>>>"))
    deleted = []
    monkeypatch.setattr(agent37, "delete", lambda did: deleted.append(did) or True)
    agent37.release("pa")
    assert [d for d, _ in agent37.POOL] == ["pa"] and not deleted
    assert agent37._pool_take("default") == "pa" and agent37.USES["pa"] == 2
    agent37.release("pa")
    assert agent37._pool_take("vm") == "pa"
    agent37.release("pa")
    assert agent37._pool_take("vm") == "pa"
    agent37.release("pa")
    agent37._pool_drain()
    assert deleted == ["pa"] and agent37.POOL == []

    agent37.POOL.append(("old", 0.0))
    agent37._pool_purge()
    assert deleted[-1] == "old" and agent37.POOL == []


def test_sweep_deletes_only_old_boxes_this_process_does_not_own(iso, monkeypatch):
    now = time.time()
    boxes = [{"id": "orphan", "created": now - 7200}, {"id": "mine", "created": now - 7200}, {"id": "young", "created": now}]
    monkeypatch.setattr(agent37, "_call", lambda method, url, *a, **k: (200, {"data": boxes}))
    deleted = []
    monkeypatch.setattr(agent37, "delete", lambda did: deleted.append(did) or True)
    agent37.LIVE.add("mine")
    assert agent37.sweep(3600) == ["orphan"] and deleted == ["orphan"]


@pytest.mark.parametrize("repo, private", [("secret.git", True), ("", False)])
def test_a_warm_box_that_held_private_or_unknown_code_never_serves_a_public_only_lane(iso, monkeypatch, repo, private):
    monkeypatch.setattr(agent37, "drs", lambda did, cmd, timeout=60: (0, "ok hit"))
    monkeypatch.setattr(agent37, "HALT", [""])
    agent37.LIVE.add("used")
    agent37.POOL.append(("used", time.time()))
    assert agent37.create("job", repo=repo, private=private) == "used"
    agent37.POOL.append(("used", time.time()))
    agent37.REPOS.clear()
    agent37.TAINT.clear()
    agent37.LIVE.clear()
    agent37.POOL.clear()
    agent37._load()
    assert "used" in agent37.TAINT, "the mark survives a restart"
    assert agent37._pool_take("vm", public_only=True) is None


def test_a_download_survives_an_empty_reply_from_a_busy_box(monkeypatch):
    replies = ["", "8:aGVsbG8="]
    monkeypatch.setattr(agent37, "drs", lambda *a, **k: (0, replies.pop(0)))
    assert agent37.get("box", "/tmp/x.patch") == b"hello"
    monkeypatch.setattr(agent37, "drs", lambda *a, **k: (0, ""))
    with pytest.raises(RuntimeError, match="download of /tmp/x.patch after 3 tries"):
        agent37.get("box", "/tmp/x.patch")


def test_a37_busy_billed_rows_reports_hours_and_unknown_without_coverage(tmp_path, monkeypatch):
    import datetime as dt
    from swarm.core import telemetry_boxes as tb
    monkeypatch.setattr(tb, "_T", {"ROOT": tmp_path, "db_path": lambda r: pathlib.Path(r) / "telemetry.db"})
    now = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.timezone.utc)
    rows = tb.a37_busy_billed_rows(tmp_path, now)
    assert len(rows) == 1 and rows[0]["billed_box_hours"] == "unknown" and rows[0]["busy_box_hours"] == "unknown"
    (tmp_path / "A37_BOXES.tsv").write_text(
        "2026-12-24T00:00:00Z\tcoverage\t-\n"
        "2026-12-24T00:00:00Z\tcreate\tb1\n"
        "2026-12-24T02:00:00Z\tdelete\tb1\n"
    )
    rows2 = tb.a37_busy_billed_rows(tmp_path, now)
    assert rows2[0]["boxes"] == "1" and rows2[0]["billed_box_hours"] == "2.00"
