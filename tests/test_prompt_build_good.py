"""build-good A/B on every framed build lane, same salted job-id arm; config switch off."""
import json
import pathlib

from swarm.core import prompt as P

REPO = pathlib.Path(__file__).resolve().parents[1]
FRAMES = json.loads((REPO / "src/swarm/core/frames.json").read_text())


def _defaults(monkeypatch, over=None):
    monkeypatch.setattr(P, "PATH", REPO / "src/swarm/core/frames.json")
    over = over or {}
    monkeypatch.setattr(P._config, "load", lambda: {**over, "frames": {"build_good": True, **over.get("frames", {})}})


def _ids():
    on = off = None
    for i in range(5000):
        tid = f"task-{i}"
        if P._hash_arm(tid, 0.5, ":build-good") and on is None: on = tid
        if not P._hash_arm(tid, 0.5, ":build-good") and off is None: off = tid
        if on and off: return on, off


def test_build_good_half_split_on_every_framed_build_lane(monkeypatch):
    _defaults(monkeypatch, {"frames": {"ab": 1}})
    on, off = _ids()
    for lane in ("prime", "primepaid", "deepseek", "opencode", "commandcode", "omp"):
        L = {"model": "intellect-4-free"} if lane.startswith("prime") else {"model": "opencode/deepseek-v4.1-flash"}
        t_on, n_on = P.wrap(on, "Fix it.", "build", lane, L)
        t_off, n_off = P.wrap(off, "Fix it.", "build", lane, L)
        assert n_on == "build-good-frame" and FRAMES["build-good"]["head"] in t_on, (lane, n_on)
        assert n_off == "build-frame" and FRAMES["build"]["head"] in t_off and FRAMES["build-good"]["head"] not in t_off, (lane, n_off)


def test_build_good_arm_is_salted_and_stable_across_chains(monkeypatch):
    _defaults(monkeypatch, {"frames": {"ab": 1}})
    on, off = _ids()
    assert P.good_arm(on) and not P.good_arm(off)
    for suffix in ("-cont", "-retry", "-rq"):
        assert P.good_arm(on + suffix) is True
        assert P.good_arm(off + suffix) is False
        assert P.wrap(on + suffix, "Fix it.", "build", "prime", {"model": "intellect-4-free"})[1] == "build-good-frame"
    assert P.good_arm(on) == P._hash_arm(on, 0.5, ":build-good")


def test_routing_off_lanes_replaces_frames_json_list(monkeypatch):
    _defaults(monkeypatch, {"frames": {"ab": 1, "off_lanes": ["apihaiku", "devin", "godeepseek", "subq"]}})
    on, _ = _ids()
    out, name = P.wrap(on, "Fix it.", "build", "vercel", {"model": "opencode/deepseek-v4.1-flash"})
    assert name == "build-good-frame" and FRAMES["build-good"]["head"] in out
    out, name = P.wrap(on, "Fix it.", "build", "apihaiku", {"model": "claude-haiku-5-5"})
    assert name is None and out == "Fix it."


def test_build_good_config_switch_off_and_off_lanes(monkeypatch):
    _defaults(monkeypatch, {"frames": {"build_good": False}})
    on, _ = _ids()
    out, name = P.wrap(on, "Fix it.", "build", "prime", {"model": "intellect-4-free"})
    assert name == "build-frame" and FRAMES["build-good"]["head"] not in out
    _defaults(monkeypatch, {"frames": {"off_lanes": ["prime"]}})
    out, name = P.wrap(on, "Fix it.", "build", "prime", {"model": "intellect-4-free"})
    assert name is None and out == "Fix it."
    out, name = P.wrap(on, "Fix it.", "build", "prime", {"model": "intellect-4-free"}, opts={"frame": "none"})
    assert name is None and out == "Fix it."


def test_off_lanes_lane_slash_kind_turns_off_one_kind_only(monkeypatch):
    _defaults(monkeypatch, {"frames": {"ab": 1, "off_lanes": ["opendesign/rv"]}})
    on, _ = _ids()
    assert P.wrap(on, "Check it.", "review", "opendesign", {"model": "glm"})[1] is None
    assert P.wrap(on, "Check it.", "review", "fireworks", {"model": "glm"})[1] == "rv-frame"
    assert P.wrap(on, "Fix it.", "build", "opendesign", {"model": "glm"})[1] == "build-good-frame"
