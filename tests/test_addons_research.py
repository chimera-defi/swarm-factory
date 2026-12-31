"""Research track: ledger, clean-reset relay, AFnF frames, plateau referee, back-off and a queue pilot round."""
import json
import pathlib
import sys
import types

import pytest

from conftest import mkrepo

REPO = pathlib.Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from swarm.addons import research as R  # noqa: E402
from swarm.core import brief as B  # noqa: E402
from swarm.core import prompt as P  # noqa: E402
from swarm.core import receipt as RC  # noqa: E402


def test_question_objective_lineage_persist(tmp_path):
    q = R.new_question(tmp_path, "q886", "Which paradigm?", "minimize new machinery", metric="effort", direction="min")
    assert q["status"] == "open" and q["direction"] == "min" and q["metric"] == "effort"
    R.lineage(tmp_path, "q886", brief="resq-q886-r1-relay", kind="relay", round_no=1, objective="minimize new machinery")
    ledger = R.load_ledger(tmp_path)
    assert set(ledger["questions"]) == {"q886"}
    assert ledger["lineage"][0]["brief"] == "resq-q886-r1-relay"
    assert ledger["questions"]["q886"]["lineage"][0]["kind"] == "relay"
    with pytest.raises(ValueError, match="already exists"):
        R.new_question(tmp_path, "q886", "again", "obj")
    with pytest.raises(ValueError, match="bad question id"):
        R.new_question(tmp_path, "Bad ID", "q", "obj")
    with pytest.raises(ValueError, match="objective"):
        R.new_question(tmp_path, "q2", "q", "")


def test_relay_is_solution_only_clean_reset_and_lints(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    R.new_question(tmp_path, "q1", "Does the coding swarm suffice?", "maximize evidence score")
    text = R.relay_brief(tmp_path, "q1", 2, cwd=str(repo), lane="fireworks", solution="candidate: use frames",
                         check="true", output="answer.md")
    assert text.startswith(f"cwd: {repo}\nlane: fireworks\n")
    assert "question: Does the coding swarm suffice?" in text.lower() or "Question: Does the coding swarm suffice?" in text
    assert "Objective: maximize evidence score" in text
    assert "candidate: use frames" in text
    assert "Do not ask for or reconstruct earlier" in text and "solution-only" in text.lower()
    assert "RESEARCH_RESULT: qid=q1 round=2" in text
    assert B.findings(text) == []
    assert text.count("RESEARCH_RESULT:") == 1


def test_afnf_arm_briefs_reuse_configured_frame(tmp_path, monkeypatch):
    R.new_question(tmp_path, "q1", "Which idea?", "maximize score")
    saved = P.conf
    P.conf = lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": {},
                      "templates": {},
                      "frames_override": None} | {"frames": {"build": {"name": "build-frame", "head": "ARM-FRAME-HEAD",
                                                                      "tail": "ARM-FRAME-TAIL"}}}
    try:
        arms = R.arm_briefs(tmp_path, "q1", 1, ideas={"cheap": "use existing queue", "frames": "reuse frames"},
                            cwd=str(tmp_path), lane="fireworks")
        assert set(arms) == {"cheap", "frames"}
        for name, text in arms.items():
            assert "ARM-FRAME-HEAD" in text and "ARM-FRAME-TAIL" in text
            assert text.count("ARM-FRAME-HEAD") == 1
            assert f"arm {name}" in text and f"arm={name}" in text
            assert B.findings(text) == []
        # different arms carry different hypotheses and ids
        assert arms["cheap"] != arms["frames"]
    finally:
        P.conf = saved


def test_shipped_research_templates_apply_to_generated_briefs(tmp_path):
    raw = json.loads((REPO / "src/swarm/core/frames.json").read_text())
    assert {"research_relay", "research_arm", "research_referee"} <= set(raw["templates"])
    saved = P.conf
    P.conf = lambda: {"enabled": True, "ab": None, "off_lanes": [], "frames": raw,
                      "templates": raw["templates"]}
    try:
        R.new_question(tmp_path, "q1", "Q?", "maximize score")
        relay = R.relay_brief(tmp_path, "q1", 1, cwd=str(tmp_path))
        out, arm = P.template("resq-q1-r1-relay", "research_relay", relay, lane="fireworks", kind="build")
        assert arm == "research_relay@1" and "clean-reset" in out
        armtext = R.arm_brief(tmp_path, "q1", 1, arm="a1", cwd=str(tmp_path), frame_name=None)
        out2, arm2 = P.template("resq-q1-r1-arm-a1", "research_arm", armtext, lane="fireworks", kind="build")
        assert arm2 == "research_arm@1" and "AFnF idea-basin arm" in out2
        ref = R.referee_brief(tmp_path, "q1", 1, cwd=str(tmp_path))
        out3, arm3 = P.template("resq-q1-r1-referee", "research_referee", ref, lane="fireworks", kind="build")
        assert arm3 == "research_referee@1" and "PLATEAU_REFEREE" in out3
        for slot, brief in [("research_relay", relay), ("research_arm", armtext), ("research_referee", ref)]:
            assert P.template("resq-q1-r1-relay", slot, brief, lane="fireworks", kind="plan")[1] == slot + "@1"
    finally:
        P.conf = saved


def test_plateau_referee_directions_patience_and_delta():
    max_ref = R.plateau_referee([1.0, 2.0, 2.0, 2.0], direction="max", patience=2)
    assert max_ref["plateau"] is True and max_ref["best"] == 2.0 and max_ref["stagnant_rounds"] == 2
    assert max_ref["best_index"] == 1
    assert R.plateau_referee([1.0, 2.0, 2.1], direction="max", patience=2, min_delta=0.05)["plateau"] is False
    assert R.plateau_referee([1.0, 1.04, 1.04], direction="max", patience=1, min_delta=0.05)["plateau"] is True
    min_ref = R.plateau_referee([5.0, 3.0, 3.0], direction="min", patience=1)
    assert min_ref["plateau"] is True and min_ref["best"] == 3.0 and min_ref["best_index"] == 1
    empty = R.plateau_referee([], patience=1)
    assert empty["plateau"] is False and empty["best"] is None


def test_record_round_records_objective_receipt_outcome_and_artifacts(tmp_path):
    R.new_question(tmp_path, "q1", "Q?", "maximize score", patience=1)
    r1 = R.record_round(tmp_path, "q1", score=1, objective="maximize score", relay_brief="resq-q1-r1-relay",
                        receipt="out/resq-q1-r1-relay.json", outcome="ok", artifact="answer.md")
    assert r1["round"] == 1 and r1["objective"] == "maximize score" and r1["receipt"].endswith(".json")
    assert r1["outcome"] == "ok" and r1["status"] == "active" and r1["plateau"]["plateau"] is False
    r2 = R.record_round(tmp_path, "q1", score=1, objective="maximize score", relay_brief="resq-q1-r2-relay",
                        receipt="out/resq-q1-r2-relay.json", outcome="ok")
    assert r2["plateau"]["plateau"] is True and r2["status"] == "plateau"
    ledger = R.load_ledger(tmp_path)
    q = ledger["questions"]["q1"]
    assert [x["round"] for x in q["rounds"]] == [1, 2]
    assert len(ledger["lineage"]) == 2 and all(e["objective"] == "maximize score" for e in ledger["lineage"])
    arts = R.write_artifacts(tmp_path, "q1")
    assert set(arts) == {"MAP.md", "LEDGER.md", "HILL_CLIMB.md", "SEAL.md"}
    assert "maximize score" in arts["LEDGER.md"].read_text()
    assert "plateau: True" in arts["HILL_CLIMB.md"].read_text()
    assert "out/resq-q1-r2-relay.json" in arts["SEAL.md"].read_text()
    assert R.status(tmp_path, "q1").startswith("q1: plateau")


def test_backoff_uses_convergence_schedule(tmp_path):
    R.new_question(tmp_path, "q1", "Q?", "maximize score")
    first = R.backoff_round(tmp_path, "q1", outcome="find", now=1000.0)
    assert first["step"] == 0 and first["interval_h"] == 3 and abs(first["due"] - 1000.0 - 3 * 3600) < 1
    empty = R.backoff_round(tmp_path, "q1", outcome="empty", now=2000.0)
    assert empty["step"] == 1 and empty["interval_h"] == 6 and abs(empty["due"] - 2000.0 - 6 * 3600) < 1
    again = R.backoff_round(tmp_path, "q1", outcome="empty", now=3000.0)
    assert again["interval_h"] == 12
    pending = R.backoff_round(tmp_path, "q1", outcome="pending", now=4000.0)
    assert pending["interval_h"] == 12 and pending["outcome"] == "pending" and pending["due"] == float("inf")
    reset = R.converge(tmp_path, "q1", outcome="find", now=5000.0, detail="score improved")
    assert reset["step"] == 0 and reset["interval_h"] == 3 and reset["reset_by"] == "score improved"


def test_pilot_round_runs_through_queue_layout_and_plateaus(tmp_path):
    root = tmp_path / "swarm"
    for d in ("queue", "taken", "done", "out", "work"):
        (root / d).mkdir(parents=True)
    repo = mkrepo(tmp_path / "repo")
    R.new_question(root, "pilot", "Can the existing swarm run one research round?", "maximize pilot score", patience=1)
    scores = []
    for rnd, value in ((1, 0.7), (2, 0.7)):
        tid = f"resq-pilot-r{rnd}-relay"
        text = R.relay_brief(root, "pilot", rnd, cwd=str(repo), lane="any", solution=f"round {rnd} solution")
        assert B.findings(text) == []
        qfile = root / "queue" / f"{tid}.md"
        qfile.write_text(text)
        assert qfile.exists()
        # the queue job finishes: brief moves to done, a receipt and STATUS row are written
        qfile.rename(root / "done" / qfile.name)
        RC.write_receipt(RC.receipt_path(root / "out", tid), RC.Receipt(task=tid, lane="test", result="ok",
                                                                        rc=0, tokens={}))
        with (root / "STATUS.tsv").open("a") as fh:
            fh.write(f"2026-12-25T00:0{rnd}Z\ttest\t{tid}\tok\tRESEARCH_RESULT score={value}\n")
        rec = R.record_round(root, "pilot", score=value, relay_brief=tid,
                             receipt=str(root / "out" / f"{tid}.json"), outcome="ok", artifact="answer.md")
        scores.append(rec)
    assert scores[0]["plateau"]["plateau"] is False
    assert scores[1]["plateau"]["plateau"] is True
    ledger = R.load_ledger(root)
    q = ledger["questions"]["pilot"]
    assert len(q["rounds"]) == 2 and q["status"] == "plateau"
    assert all(r["objective"] == "maximize pilot score" for r in q["rounds"])
    assert all(r["outcome"] == "ok" and pathlib.Path(r["receipt"]).exists() for r in q["rounds"])
    assert [e["kind"] for e in ledger["lineage"]] == ["round", "round"]


def test_cli_actions(tmp_path, capsys):
    root = tmp_path / "swarm"
    root.mkdir()
    ns = types.SimpleNamespace(action="new", args=["q1"], question="Q?", objective="max score",
                               metric=None, direction=None, baseline=None, root=root)
    assert "q1: open" in R.cli(ns, root=root)
    out_brief = tmp_path / "relay.md"
    ns = types.SimpleNamespace(action="relay", args=["q1"], repo=str(tmp_path), lane="any", round=1,
                               solution_file=None, out=str(out_brief), root=root)
    assert str(out_brief) in R.cli(ns, root=root) and out_brief.exists()
    ns = types.SimpleNamespace(action="score", args=["q1", "0.5"], objective=None, brief="b1",
                               receipt="r1", outcome="ok", artifact="", arm="", root=root)
    assert "r1: score=0.5" in R.cli(ns, root=root)
    ns = types.SimpleNamespace(action="backoff", args=["q1"], outcome="find", root=root)
    assert "3h" in R.cli(ns, root=root)


def test_cli_keeps_other_questions_in_shared_artifacts(tmp_path):
    root = tmp_path / "swarm"
    root.mkdir()
    for qid in ("q1", "q2"):
        ns = types.SimpleNamespace(action="new", args=[qid], question=f"Question {qid}?",
                                   objective=f"max {qid} score", metric=None, direction=None,
                                   baseline=None, root=root)
        assert f"{qid}: open" in R.cli(ns, root=root)
    ns = types.SimpleNamespace(action="score", args=["q2", "0.5"], objective=None, brief="b2",
                               receipt="r2", outcome="ok", artifact="", arm="", root=root)
    assert "q2 r1: score=0.5" in R.cli(ns, root=root)
    d = R.research_dir(root)
    for name in ("MAP.md", "LEDGER.md"):
        text = (d / name).read_text()
        assert "q1" in text and "q2" in text


def test_artifacts_qid_keeps_other_questions_in_shared_artifacts(tmp_path):
    root = tmp_path / "swarm"
    root.mkdir()
    for qid in ("q1", "q2"):
        ns = types.SimpleNamespace(action="new", args=[qid], question=f"Question {qid}?",
                                   objective=f"max {qid} score", metric=None, direction=None,
                                   baseline=None, root=root)
        assert f"{qid}: open" in R.cli(ns, root=root)
    ns = types.SimpleNamespace(action="score", args=["q1", "0.4"], objective=None, brief="b1",
                               receipt="r1", outcome="ok", artifact="", arm="", root=root)
    assert "q1 r1: score=0.4" in R.cli(ns, root=root)
    ns = types.SimpleNamespace(action="score", args=["q2", "0.5"], objective=None, brief="b2",
                               receipt="r2", outcome="ok", artifact="", arm="", root=root)
    assert "q2 r1: score=0.5" in R.cli(ns, root=root)
    ns = types.SimpleNamespace(action="artifacts", args=["q1"], root=root)
    paths = R.cli(ns, root=root).splitlines()
    assert len(paths) == 4
    for name in ("MAP.md", "LEDGER.md", "HILL_CLIMB.md", "SEAL.md"):
        text = (R.research_dir(root) / name).read_text()
        assert "q1" in text and "q2" in text, name


def test_referee_uses_saved_thresholds_unless_overridden(tmp_path):
    R.new_question(tmp_path, "q1", "Which design?", "maximize score", patience=7, min_delta=0.25)
    ref = R.referee_brief(tmp_path, "q1", cwd=str(tmp_path))
    assert "patience=7, min_delta=0.25" in ref
    override = R.referee_brief(tmp_path, "q1", cwd=str(tmp_path), patience=3, min_delta=0)
    assert "patience=3, min_delta=0.0" in override


def test_configured_research_prefix(tmp_path, monkeypatch):
    cfg = tmp_path / "routing.json"
    cfg.write_text(json.dumps({"research": {"id_prefix": "study-"}}))
    monkeypatch.setattr(R.settings.config, "active_path", lambda: cfg)
    R.new_question(tmp_path, "q1", "Q?", "maximize score")
    assert "study-q1-" in R.map_doc(R.load_ledger(tmp_path))
    templates = json.loads((REPO / "src/swarm/core/frames.json").read_text())["templates"]
    for role in ("relay", "arm", "referee"):
        entry = templates["research_" + role]
        assert P._eligible(entry, "free", "build", "study-q1-r1-" + role, entry["requires"])
        assert not P._eligible(entry, "free", "build", "resq-q1-r1-" + role, entry["requires"])
