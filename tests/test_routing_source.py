"""Where routing.json comes from, and how lanes and caps are read from it. Hermetic: tmp_path only, no network, no live ~/.config."""
import importlib
import json
import os
import pathlib

import pytest

from swarm.core import config

REPO = pathlib.Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "examples" / "routing.example.json"


@pytest.fixture
def cfg_module(monkeypatch):
    """Re-import config so PATH is recomputed from the env the test sets; restored from the session env afterwards."""
    def reload(**env):
        for k in ("SWARM_ROUTING", "CRSS_HOME"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        return importlib.reload(config)
    yield reload
    monkeypatch.undo()
    importlib.reload(config)


def _example(tmp_path, name="routing.json", edit=None):
    r = json.loads(EXAMPLE.read_text())
    r["site"].update(launcher="launcher-a", coordinator="coordinator-a", fallback="status-desk")
    if edit: edit(r)
    p = tmp_path / name
    p.write_text(json.dumps(r))
    return p


def test_swarm_routing_overrides_path(tmp_path, cfg_module):
    override = tmp_path / "elsewhere" / "custom.json"
    home = tmp_path / "crss"
    m = cfg_module(SWARM_ROUTING=override, CRSS_HOME=home)
    assert m._env_path() == override
    assert m.PATH == override


def test_without_swarm_routing_uses_crss_home(tmp_path, cfg_module):
    m = cfg_module(CRSS_HOME=tmp_path)
    assert m._env_path() == tmp_path / "routing.json"
    assert m.PATH == tmp_path / "routing.json"


def test_bad_file_falls_back_to_newest_good_backup(tmp_path, cfg_module, capsys):
    live = tmp_path / "routing.json"
    live.write_text("{ not json")
    old_good = _example(tmp_path, "routing.bak-0101000000")
    new_good = _example(tmp_path, "routing.bak-0202000000",
                        edit=lambda r: r["lanes"]["local"].__setitem__("cap", 3))
    os.utime(old_good, (1_000_000_000, 1_000_000_000))
    os.utime(new_good, (2_000_000_000, 2_000_000_000))
    m = cfg_module(SWARM_ROUTING=live)
    cfg = m.load()
    assert cfg["lanes"]["local"]["cap"] == 3
    err = capsys.readouterr().err
    assert "using routing.bak-0202000000" in err


def test_bad_file_skips_bad_backup_for_next_good_one(tmp_path, cfg_module):
    live = tmp_path / "routing.json"
    live.write_text("{}")
    newest_bad = tmp_path / "routing.bak-0303000000"
    newest_bad.write_text("not json either")
    os.utime(newest_bad, (3_000_000_000, 3_000_000_000))
    good = _example(tmp_path, "routing.bak-0101000000")
    os.utime(good, (1_000_000_000, 1_000_000_000))
    m = cfg_module(SWARM_ROUTING=live)
    assert m.load()["lanes"].keys() == {"local"}


def test_bad_optional_key_is_warned_and_ignored_on_load(tmp_path, cfg_module, capsys):
    def edit(r):
        r.setdefault("tuning", {})["token_cap_arm"] = "yes"
        r["frames"] = {"enabled": True, "salts": {"trial": ":x"}}
    live = _example(tmp_path, edit=edit)
    m = cfg_module(SWARM_ROUTING=live)
    cfg = m.load()
    assert "token_cap_arm" not in (cfg.get("tuning") or {})
    assert cfg["frames"] == {"enabled": True, "salts": {"trial": ":x"}}
    err = capsys.readouterr().err
    assert "ignoring bad optional key" in err and "tuning.token_cap_arm" in err
    from swarm.core.landing import restack
    assert restack._landing_cfg() == (cfg.get("landing") or {})
    with pytest.raises(SystemExit, match="token_cap_arm"):
        m.load(strict=True)


def test_several_bad_optional_list_entries_are_all_dropped_on_load(tmp_path, cfg_module, capsys):
    live = _example(tmp_path, edit=lambda r: r.__setitem__("landing", {"hold": [{"repo": ""}, {"repo": ""}]}))
    m = cfg_module(SWARM_ROUTING=live)
    cfg = m.load()
    assert cfg["landing"]["hold"] == [], "both bad holds are dropped, never one shifted onto the next"
    err = capsys.readouterr().err
    assert "landing.hold[0]" in err and "landing.hold[1]" in err
    with pytest.raises(SystemExit, match="landing.hold"):
        m.load(strict=True)


def test_bad_file_with_no_good_backup_raises(tmp_path, cfg_module):
    live = tmp_path / "routing.json"
    live.write_text("{ not json")
    m = cfg_module(SWARM_ROUTING=live)
    with pytest.raises(SystemExit, match="routing file .* is bad"):
        m.load()


def test_lane_models_and_caps_come_from_routing_json(tmp_path, cfg_module):
    def edit(r):
        r["lanes"]["local"]["max_cap"] = 4
        r["lanes"]["spare"] = {**r["lanes"]["local"], "model": "other/model", "cap": 2, "max_cap": 2}
        r["kinds"]["build"].append("spare")
    live = _example(tmp_path, edit=edit)
    m = cfg_module(SWARM_ROUTING=live)
    cfg = m.load()
    assert cfg["lanes"]["local"]["model"] == "provider/model-name"
    assert cfg["lanes"]["local"]["cap"] == 1 and cfg["lanes"]["local"]["max_cap"] == 4
    assert cfg["lanes"]["spare"]["model"] == "other/model" and cfg["lanes"]["spare"]["cap"] == 2
    assert m.lane(cfg, "spare")["max_cap"] == 2


def test_prompt_shares_pools_tier_entries():
    from swarm.core import pools, prompt
    assert prompt._tier_entries is pools._tier_entries


def test_cap_above_max_cap_is_rejected_from_file(tmp_path, cfg_module):
    def edit(r):
        r["lanes"]["local"]["cap"] = 5
        r["lanes"]["local"]["max_cap"] = 2
    m = cfg_module(SWARM_ROUTING=_example(tmp_path, edit=edit))
    with pytest.raises(SystemExit, match="cap must be <= max_cap"):
        m.load(strict=True)
