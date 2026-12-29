"""brief.ignored_lane_pins: a pin to a listed lane runs as lane: any, never waiting for that lane."""
import os
import time

from conftest import lane, mkrepo
from swarm.core import settings

CFG = {"brief": {"ignored_lane_pins": ["devin", "devinhaiku", "devinsonnet"]}}


def test_effective_lane_and_unpinned_text_follow_the_config_key():
    assert settings.effective_lane("devinsonnet", CFG) == "any"
    assert settings.effective_lane("other", CFG) == "other"
    assert settings.effective_lane("devin", {"brief": {"ignored_lane_pins": []}}) == "devin"
    text = "cwd: /r\nlane: devinhaiku\nBrowse the page and report.\n"
    assert settings.unpinned_text(text, CFG) == "cwd: /r\nlane: any\nBrowse the page and report.\n"
    assert settings.unpinned_text(text, {}) == text


def test_an_ignored_pin_is_taken_by_a_non_devin_lane_at_once(swarm_stack, tmp_path, monkeypatch):
    lanes = {"devin": lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1, keep_pins="wait"),
             "other": lane(model="f/m", gateway="g", cap=1)}
    st = swarm_stack(lanes, brief=CFG["brief"])
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    repo = mkrepo(tmp_path / "repo")
    body = "Browse the page in a browser and commit the fix.\n"
    assert r.kept_pin("devin", "other") is False, "keep_pins on an ignored lane holds nothing"
    assert r.lane_refuses_brief("other", "browser-job", "devin", str(repo), body, {}, False, 1, 60) == ""
    f = st.root / "queue" / "browser-job.md"
    f.write_text(f"cwd: {repo}\nlane: devin\n{body}")
    os.utime(f, (time.time() - 60,) * 2)   # one minute old: the old 10-minute relane cannot be what takes it
    t = r.take("other")
    assert t and t["id"] == "browser-job", "a non-Devin lane takes the Devin-pinned brief without waiting"
    assert "lane: any" in (st.root / "taken" / "browser-job.md").read_text()


def test_queue_brief_never_writes_an_ignored_lane(swarm_stack, tmp_path, monkeypatch):
    lanes = {"devin": lane(tool="devin", model="swe-2-1-max", gateway="d", cap=1),
             "other": lane(model="f/m", gateway="g", cap=1)}
    st = swarm_stack(lanes, brief=CFG["brief"])
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    f = st.root / "queue" / "retry-job.md"
    assert r.queue_brief(f, f"cwd: {repo}\nlane: devinhaiku\nBrowse the page and commit.\n", hold_running=False)
    text = f.read_text()
    assert "lane: any" in text and "devinhaiku" not in text
