"""Focused regression tests for the QUALITY_1223 findings that already have a fix in the tree.

Finding 2: a residue-*/rnl-* ruling printed only between TSV-BEGIN/TSV-END in the job log counts as the answer for
`telemetry.outcome` and `telemetry.status_nochange` (as `ingest_failures`/`ok_noop_row` already did).
Finding 3: `media_cap.Budget` enforces the documented $0 day cap even when `day_usd` is absent from the config.
Finding 4: a `media:` header ahead of `where:`/`run:`/`by:` parses in both the `swarm` CLI and `swarm.core.brief`,
without stopping header scanning.
Finding 5: `swarm.host_hold_line` returns the held line (it reads /proc/loadavg) instead of raising a NameError that
the outer `except` swallowed.

Run: python3 -m pytest tests/test_quality_829.py -q
"""
import datetime as dt
import importlib.machinery, importlib.util, pathlib, subprocess, sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _swarm():
    loader = importlib.machinery.SourceFileLoader("swq829", str(REPO / "swarm"))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("swq829", loader))
    loader.exec_module(m)
    return m


def test_log_only_rulings_count_for_outcome_and_status_nochange(tmp_path, monkeypatch):
    """Finding 2: the ruling block lives only in the log; the same row is a no-op once it is gone."""
    from swarm.core import telemetry as T
    for n in ("done", "taken", "queue", "out", "work"):
        (tmp_path / n).mkdir()
    brief = ("Rule on 1 old unmerged branch.\n"
             "Write /x/rulings/residue-x-1-1223.tsv: branch<TAB>sha<TAB>ruling; one row per branch, all 1.\n"
             "If that path is not writable, print the rows between TSV-BEGIN and TSV-END.\n")
    (tmp_path / "done" / "residue-x-1-1223.md").write_text("cwd: /w/repo\nlane: free\n" + brief)
    log = tmp_path / "out" / "residue-x-1-1223.free.log"
    log.write_text("TSV-BEGIN\nlane/1\tabc1234\tin-main\trun.py:1\tok\nTSV-END\n" + "x\n" * 3000)
    monkeypatch.setattr(T, "ROOT", tmp_path)
    now = dt.datetime.now(dt.timezone.utc)
    row = ["t", "free", "residue-x-1-1223", "noop", "no-change", "10s", "residue-x-1-1223.free.log"]

    o = T.outcome("residue-x-1-1223", "free", "noop", "no-change", now, now, [])
    assert o["ok"] == 1 and o["fail_cause"] is None, o
    assert T.status_nochange(row) is False

    log.write_text("x\n" * 3000)   # the same brief with no ruling block is a lane no-op
    o2 = T.outcome("residue-x-1-1223", "free", "noop", "no-change", now, now, [])
    assert o2["ok"] == 0 and o2["fail_cause"] == "noop", o2
    assert T.status_nochange(row) is True


def test_budget_missing_day_usd_still_applies_the_zero_day_cap():
    """Finding 3: an absent day_usd must not silently bypass the $0 day cap."""
    from swarm.addons import media as m
    calls = []
    with pytest.raises(m.Refused, match="day_cap"):
        m.Budget(conf={"job_usd": 1, "prices": {"img": 0.1}}).call("img", 1, lambda model, units: calls.append(model))
    assert calls == []
    b = m.Budget(conf={"job_usd": 1, "prices": {"img": 0.1}})
    assert b.day_cap == 0 and b.day_spent == 0


def test_media_header_ahead_of_where_and_by_parses_in_swarm_and_brief():
    """Finding 4: media: before where:/by: is a header, not task text, in both parsers."""
    import routing
    from swarm.core import history as sr
    from swarm.core import brief as B
    sw = _swarm()
    assert "media" in routing.HEADER_KEYS and "media" in sw.KEYS
    assert sw.OPTIONAL.match("media:") and sr.OPTION_RE.match("media:")
    assert "media" in B.KEYS

    text = "cwd: /x\nlane: any\nmedia: music calm\nwhere: host\nby: run:a\nDo it.\n"
    h, body = sw.header(text)
    assert h.get("media") == "music calm" and h.get("where") == "host" and h.get("by") == "run:a"
    assert body.startswith("Do it.")

    bh, bbody = B.parse_headers(text)
    assert bh.get("media") == "music calm" and bh.get("where") == "host" and bh.get("by") == "run:a"
    assert bbody.startswith("Do it.")


def test_host_hold_line_returns_the_held_line_without_nameerror(tmp_path, monkeypatch):
    """Finding 5: host_hold_line formats the load it reads, so it must not raise NameError."""
    import types
    fake = types.ModuleType("run")   # host_hold_line only calls into run for queued briefs; the queue is empty here
    fake.box_guards = lambda lane: True
    fake.offload_why = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, "run", fake)
    sw = _swarm()
    monkeypatch.setattr(sw, "host_held", lambda root: True)
    (tmp_path / "queue").mkdir()
    line = sw.host_hold_line({"lanes": {}}, tmp_path, {})
    assert line.startswith("held: host load ") and "wait for a box" in line, line

    # 12-24: a brief its own repo rules hold does not wait for a box; a review does, take() caps none
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    for n in ("free-1", "blocked-1", "rv-x-1"): (tmp_path / "queue" / f"{n}.md").write_text(f"cwd: {tmp_path / 'r'}\nlane: any\nDo it.\n")
    fake.offload_why = lambda *a, **k: "load"
    fake.queued_block = lambda p, root=None: {"blocked-1": "overlap f.py with x", "rv-x-1": "repo cap 2/2"}.get(p.stem, "hold")
    assert "2 wait for a box" in sw.host_hold_line({"lanes": {"a": {"tool": "opencode"}}}, tmp_path, {})

    monkeypatch.setattr(sw, "host_held", lambda root: False)
    assert sw.host_hold_line({"lanes": {}}, tmp_path, {}) == ""
