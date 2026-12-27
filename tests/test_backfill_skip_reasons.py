"""The refill skip breakdown: each skipped row names its reason in the backfill line."""
from types import SimpleNamespace

from swarm.core import queue, settings


def test_backfill_breaks_skips_down_by_reason(tmp_path, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "site.asks_file", ("ASKS.md", ""))
    monkeypatch.setitem(settings.SETTINGS, "refill.enabled", (True, ""))
    root = tmp_path / "root"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True)
    added = []
    rows = [
        ("1", "t", "pytest test_x.py", "- [ ] 1 | d | docs only | owner | none | x"),
        ("2", "t", "pytest test_x.py", "- [ ] 2 | d | fix parser | owner | pytest fixture | x"),
        ("3", "t", "pytest test_x.py", "- [ ] 3 | d | operator sign-in | owner | check fixture | x"),
        ("4", "t", "pytest test_x.py", "- [ ] 4 | d | old row | owner | none | x"),
    ]
    why = {"1": "no runnable check", "2": "no repo", "3": "gated", "4": "no repo"}
    env = SimpleNamespace(
        ROOT=root, QUALITY="", DRY=True, DRAFTS=root / "drafts", WS="", LEDGER=root,
        intake=lambda: ([], 0), queued_count=lambda supply=True: 0,
        read=lambda p: "", landed_file=lambda r: r / "landed.txt",
        open_rows=lambda: iter(rows),
        bounded=lambda rid, title, check, line: (None, why[rid]),
        seen=lambda base, landed, repo: base == "bf-4",
        said_done=lambda base: None, row_work_exists=lambda repo, line: True,
        brief_text=lambda repo, rid, title, check: "",
        add_brief=lambda bid, text: added.append(bid) or True,
        draft=lambda st, vague, gated=False: "",
        model_loop=lambda st, name, body: body(),
        sw=SimpleNamespace(load=lambda: {"lanes": {}, "site": {"owners": {}}}),
        git=lambda *a: "",
        repo_of=lambda s: "",
    )
    line = queue.backfill({}, env=env)
    assert "skipped 1 no runnable check, 1 no repo, 1 gated, 1 already seen" in line, line
    assert "rows without repo/check" not in line, line
    assert not added, added
