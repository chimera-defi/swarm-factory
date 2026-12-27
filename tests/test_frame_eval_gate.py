"""Frame and template prompt texts carry eval provenance; A/B arms keep a reproducible salt."""
import copy
import json

from conftest import REPO
from swarm.core import config as C
from swarm.core import prompt as P


def _shipped():
    return (json.loads((REPO / "src/swarm/core/frames.json").read_text()),
            json.loads((REPO / "src/swarm/core/frame_evals.json").read_text()))


def test_shipped_frame_and_template_texts_have_eval_records():
    raw, rows = _shipped()
    assert P.eval_gate_problems(raw, rows, enabled=True) == []


def test_a_head_or_tail_change_without_a_matching_record_fails():
    raw, rows = _shipped()
    for part in ("head", "tail"):
        changed = copy.deepcopy(raw)
        changed["build"][part] += " Changed without evidence."
        problems = P.eval_gate_problems(changed, rows)
        assert any("frame.build" in p and "lacks a matching" in p for p in problems), problems


def test_next_needs_only_a_trial_but_promotion_needs_a_result():
    raw = {"frames": {"build": {"name": "x-frame", "version": 1, "head": "BASE", "tail": "T",
                                "next": {"head": "NEXT", "version": 2, "share": 0.25, "salt": "fx974"}}}}
    base = raw["frames"]["build"]
    rows = [
        {"name": "x-frame", "version": 1, "sha256": P.text_sha(base), "evidence": "eval: baseline"},
        {"name": "x-frame", "version": 2, "sha256": P.text_sha({"head": "NEXT", "tail": "T"}),
         "evidence": "trial: fx974, 0.25"},
    ]
    assert P.eval_gate_problems(raw, rows) == []

    promoted = copy.deepcopy(raw)
    frame = promoted["frames"]["build"]
    frame.update(head="NEXT", version=2)
    del frame["next"]
    problems = P.eval_gate_problems(promoted, rows)
    assert any("promoted but has only trial evidence" in p for p in problems), problems

    rows[1]["evidence"] = "grandfathered"
    assert any("grandfathered evidence" in p for p in P.eval_gate_problems(promoted, rows))
    rows[1]["evidence"] = "ab: mature landed share improved"
    assert P.eval_gate_problems(promoted, rows) == []


def test_trial_record_must_match_the_configured_salt_and_share():
    raw = {"templates": {"slot": {"name": "slot", "version": 1,
                                  "next": {"tail": "NEXT", "version": 2, "share": 0.25, "salt": "fx974"}}}}
    slot = raw["templates"]["slot"]
    row = {"name": "slot", "version": 2, "sha256": P.text_sha({"head": "", "tail": "NEXT"}), "evidence": "trial: fx974, 0.25"}
    rows = [{"name": "slot", "version": 1, "sha256": P.text_sha(slot), "evidence": "grandfathered"}, row]
    assert P.eval_gate_problems(raw, rows) == []
    for evidence, want in (("trial: other, 0.25", "salt"), ("trial: fx974, 0.5", "share"), ("trial: fx974", "malformed")):
        row["evidence"] = evidence
        assert any(want in p for p in P.eval_gate_problems(raw, rows)), evidence


def _ids_where_custom_and_default_differ():
    on = off = None
    for i in range(5000):
        jid = f"fx-{i}"
        custom = P._hash_arm(jid, 0.5, ":fx974")
        default = P._hash_arm(jid, 0.5, P.SALT)
        on = on or (jid if custom and not default else None)
        off = off or (jid if default and not custom else None)
        if on and off:
            return on, off
    raise AssertionError("no distinguishing ids")


def test_next_arm_uses_its_salted_job_hash_and_retries_keep_it(monkeypatch):
    on, off = _ids_where_custom_and_default_differ()
    frame = {"build": {"name": "x-frame", "version": 1, "head": "BASE",
                       "next": {"head": "NEXT", "version": 2, "share": 0.5, "salt": "fx974"}}}
    templates = {"slot": {"name": "slot", "version": 1,
                          "next": {"tail": "NEXT", "version": 2, "share": 0.5, "salt": "fx974"}}}
    monkeypatch.setattr(P, "conf", lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": frame, "templates": templates})
    assert P.wrap(on, "Do it.", "build", "free")[1] == "x-frame@2"
    assert P.wrap(off, "Do it.", "build", "free")[1] == "x-frame@1"
    assert P.wrap(on + "-retry", "Do it.", "build", "free")[1] == "x-frame@2"
    assert P.template(on, "slot", "Base.", lane="free", kind="build")[1] == "slot@2"
    assert P.template(off, "slot", "Base.", lane="free", kind="build")[1] == "slot@1"
    assert P._hash_arm(on + "-retry", 0.5, ":fx974") == P._hash_arm(on, 0.5, ":fx974")
    assert P._hash_arm(off + "-cont", 0.5, ":fx974") == P._hash_arm(off, 0.5, ":fx974")


def test_eval_gate_config_switch_and_schema(monkeypatch):
    bad = {"frames": {"build": {"name": "x", "head": "new"}}}
    assert P.eval_gate_problems(bad, [])
    assert P.eval_gate_problems(bad, [], enabled=False) == []
    monkeypatch.setattr(P, "PATH", REPO / "src/swarm/core/frames.json")
    monkeypatch.setattr(P._config, "load", lambda: {"frames": {"eval_gate": False}})
    assert P.conf()["eval_gate"] is False

    cfg = {"schedule": {"total": 1}, "lanes": {}, "kinds": {}, "quota": {},
           "repos": {"workspace": "/tmp/work", "public": [], "safe": [], "private": [], "shared_dirs": []},
           "frames": {"eval_gate": "yes"}}
    assert any("frames.eval_gate" in e for e in C.validate(cfg))
    cfg["frames"]["eval_gate"] = False
    assert not any("frames.eval_gate" in e for e in C.validate(cfg))


def _point_at(monkeypatch, tmp_path, frames, rows):
    (tmp_path / "frames.json").write_text(json.dumps(frames))
    (tmp_path / "frame_evals.json").write_text(json.dumps(rows))
    monkeypatch.setattr(P, "PATH", tmp_path / "frames.json")
    monkeypatch.setattr(P._config, "load", lambda: {})


def test_eval_gate_blocks_an_eval_less_edit_at_prompt_build(tmp_path, monkeypatch):
    base = {"name": "gated-frame", "version": 1, "head": "HEAD", "tail": "TAIL"}
    rows = [{"name": "gated-frame", "version": 1, "sha256": P.text_sha(base), "evidence": "eval: baseline"}]
    _point_at(monkeypatch, tmp_path, {"eval_gate": True, "frames": {"build": base}}, rows)
    out, name = P.wrap("t1", "Do it.", "build", "free")
    assert name == "gated-frame@1" and "HEAD" in out

    edited = {**base, "head": "HEAD changed without evidence"}
    _point_at(monkeypatch, tmp_path, {"eval_gate": True, "frames": {"build": edited}}, rows)
    assert P.wrap("t1", "Do it.", "build", "free") == ("Do it.", None)

    _point_at(monkeypatch, tmp_path, {"eval_gate": False, "frames": {"build": edited}}, rows)
    out, name = P.wrap("t1", "Do it.", "build", "free")
    assert name == "gated-frame@1" and "HEAD changed" in out


def test_eval_gate_blocks_template_slots_at_prompt_build(tmp_path, monkeypatch):
    slot = {"name": "slot", "version": 1, "head": "SH"}
    _point_at(monkeypatch, tmp_path, {"eval_gate": True, "templates": {"slot": slot}}, [])
    assert P.template("t1", "slot", "Base.", lane="free", kind="build") == ("Base.", None)
    _point_at(monkeypatch, tmp_path, {"eval_gate": False, "templates": {"slot": slot}}, [])
    assert P.template("t1", "slot", "Base.", lane="free", kind="build")[1] == "slot@1"
