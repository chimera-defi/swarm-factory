"""DeepSeek prompt line: every DeepSeek lane and kind gets it, others do not, once, opt-out honoured."""
import json
import pathlib

from swarm.core import prompt as P

LINE = json.loads((pathlib.Path(__file__).resolve().parents[1] / "src/swarm/core/frames.json").read_text())["deepseek_line"]
DEEP = {
    "deepseek": {"model": "opencode/deepseek-v4.1-flash"},
    "free": {"model": "opencode/deepseek-v4.1-flash-free"},
    "omp": {"model": "omp/deepseek/deepseek-v4.1-flash"},
    "commandcode": {"model": "commandcode/deepseek/deepseek-v4.1-flash", "fast_model": "commandcode/deepseek/deepseek-v4.1-flash-fast"},
    "vercel": {"model": "vercel/deepseek/deepseek-v4.1-flash"},
    "fireworks": {"model": "fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex", "models": ["fireworks/accounts/fireworks/routers/deepseek-v4p1-flash-1214-flex"]},
    "opendesign": {"model": "opendesign/deepseek-v4.1-flash"},
    "antseed": {"model": "antseed/deepseek-v4-1-flash"},
    "godeepseek": {"model": "opencode-go/deepseek-v4.1-flash"},
    "flyrouter": {"model": "flyrouter/deepseek-v4.1-flash-1214-free"},
    "engy": {"model": "deepseek-v4.1-flash-1214"},
    "wafer": {"model": "DeepSeek-V4.1-Flash-1214"},
    "infernet": {"model": "deepseek-v4.1-flash-1214"},
    "makora": {"model": "deepseek-v4.1-flash-1214"},
    "siliconflow": {"model": "deepseek-v4.1-flash-1214"},
    "otherds": {"model": "x/deepseek-chat"},
    "dsv3": {"model": "x/deepseek-v3"},
    "dsboost": {"boost": {"model": "x/deepseek-v4.1-flash"}},
    "dsmodels": {"models": ["deepseek/deepseek-v4.1-flash"]},
    "dslight": {"light_model": "x/deepseek-v4.1-flash"},
    "dsspeed": {"fast_1214_model": "x/deepseek-v4.1-flash"},
    "dstier": {"tiers": {"normal": [{"model": "x/deepseek-v4.1-flash"}, "x/deepseek-v4.1-flash-free"]}},
    "dstbm": {"trailer_by_model": {"deepseek-v4.1-flash": "DeepSeek <noreply@deepseek.com>"}},
}
NON_DEEP = {
    "hy4free": {"model": "opencode/hy4-flash-free"},
    "mimofree": {"model": "opencode/mimo-v2.6-flash-free"},
    "savant": {"model": "opencode/subq-savant-1.4-free"},
    "haiku": {"model": "claude-haiku-5-5"},
    "prime": {"model": "intellect-4-free"},
    "devin": {"model": "swe-2-1-max"},
    "flashnon": {"model": "opencode/otherflash-v4.1-flash"},
    "autoalias": {"model": "fireworks/auto"},
    "nullmodel": {"model": None},
}


def _defaults(monkeypatch):
    monkeypatch.setattr(P, "PATH", pathlib.Path(__file__).resolve().parents[1] / "src/swarm/core/frames.json")
    monkeypatch.setattr(P._config, "load", lambda: {})


def test_deepseek_line_reaches_every_deepseek_kind_and_off_lane(monkeypatch):
    _defaults(monkeypatch)
    for lane, cfg in DEEP.items():
        for kind in ("build", "review", "scan", "plan"):
            out, _ = P.wrap("task-1", "Do it.", kind, lane, cfg)
            assert out.count(LINE) == 1, (lane, kind, out)
    assert P.wrap("task-1", "Do it.", "build", "vercel", DEEP["vercel"])[0].count(LINE) == 1


def test_deepseek_line_never_reaches_non_deepseek_lanes(monkeypatch):
    _defaults(monkeypatch)
    for lane, cfg in NON_DEEP.items():
        for kind in ("build", "review", "scan", "plan"):
            out, _ = P.wrap("task-1", "Do it.", kind, lane, cfg)
            assert LINE not in out, (lane, kind, out)


def test_deepseek_line_is_never_added_twice(monkeypatch):
    _defaults(monkeypatch)
    once, _ = P.wrap("task-2", "Do it.", "build", "deepseek", DEEP["deepseek"])
    twice, _ = P.wrap("task-2", once, "build", "deepseek", DEEP["deepseek"])
    assert once == twice and once.count(LINE) == 1
    monkeypatch.setattr(P._config, "load", lambda: {"frames": {"ab": 0}})   # no frame, so only the line could be added
    pre = f"Do it.\n\n{LINE}\n"
    assert P.wrap("task-2", pre, "build", "deepseek", DEEP["deepseek"])[0] == pre


def test_frame_none_and_config_off_opt_out(monkeypatch):
    _defaults(monkeypatch)
    for kind in ("build", "review", "scan", "plan"):
        assert P.wrap("task-3", "Do it.", kind, "deepseek", DEEP["deepseek"], opts={"frame": "none"}) == ("Do it.", None)
    monkeypatch.setattr(P._config, "load", lambda: {"frames": {"deepseek_line": ""}})
    out, _ = P.wrap("task-3", "Do it.", "build", "deepseek", DEEP["deepseek"])
    assert LINE not in out
    monkeypatch.setattr(P._config, "load", lambda: {"frames": {"enabled": False}})
    out, _ = P.wrap("task-3", "Do it.", "build", "deepseek", DEEP["deepseek"])
    assert LINE not in out and out == "Do it."
