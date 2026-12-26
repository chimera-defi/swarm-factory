"""OpenCode 2 JSONL logs are decoded wherever addons read a job log for a brief or a marker."""
import datetime as dt
import json
import pathlib
import types

from swarm.addons import feedback, operator
from swarm.core.landing import ready

OC2 = "\n".join(json.dumps(e) for e in [
    {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": "Review of the branch:\nFix the parser.\nVERDICT: fix first\n"}},
    {"type": "step_finish", "sessionID": "s1", "part": {"tokens": {"input": 10, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}, "cost": 0.001}},
]) + "\n"


def test_fixf_log_lines_decodes_an_oc2_log(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "j1.fw.log").write_text(OC2)
    env = types.SimpleNamespace(ROOT=tmp_path)
    lines = feedback._fixf_log_lines("j1", "fw", env=env)
    assert any("Fix the parser." in l for l in lines), lines
    assert not any(l.lstrip().startswith('{"type"') for l in lines), lines


def test_review_fixes_brief_tail_decodes_an_oc2_review_log(tmp_path):
    for d in ("out", "done", "queue", "taken", "queue-merged", "queue-parked"):
        (tmp_path / d).mkdir()
    log = tmp_path / "out" / "rv-a-1.fw.log"
    log.write_text(OC2)
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    (tmp_path / "done" / "rv-a-1.md").write_text(f"cwd: {tmp_path}\nlane: any\nReview the branch.\n")
    added = []
    git = lambda repo, *a: ".git" if "--git-common-dir" in a else ("abc" if "--verify" in a else "")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, FIX_SINCE=now - 60, FIX_PER_RUN=5,
        land_ready=types.SimpleNamespace(review_outcome=ready.review_outcome, wants_fix=ready.wants_fix,
                                         dropped_branches=lambda root: set(), listing=ready.listing,
                                         starting=ready.starting, base_of=lambda repo: "main", git=git),
        landed_branch=lambda repo, branch: False,
        add_brief=lambda bid, text: added.append((bid, text)) or True,
        swarm=lambda *a: (0, ""),
    )
    assert "fx-a-1" in operator.review_fixes({}, env=env)
    assert added and added[0][0] == "fx-a-1"
    text = added[0][1]
    assert "Fix the parser." in text and '{"type"' not in text, text


def test_feedback_human_marker_reads_an_oc2_draft_log(tmp_path, monkeypatch):
    drafts = tmp_path / "drafts"; drafts.mkdir()
    posted = []
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    (tmp_path / "FEEDBACK.tsv").write_text(
        "\t".join(["ab12cd", ts, "alice", "bug", "drafting", "", "", "1", "row", "", ""]) + "\n")
    (tmp_path / "STATUS.tsv").write_text("00:00Z\tduty\tdraft-rows-fb-test\tok\n")
    (tmp_path / "out").mkdir()
    oc2 = "\n".join(json.dumps(e) for e in [
        {"type": "tool_use", "sessionID": "s1", "part": {"text": "human: ab12cd from a tool\n"}},
        {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": "human: ab12cd needs a person\n"}},
    ]) + "\n"
    (tmp_path / "out" / "draft-rows-fb-test.deepseek.log").write_text(oc2)
    (drafts / "rows-draft-rows-fb-test.md").write_text("ab12cd: x\n")
    env = types.SimpleNamespace(
        ROOT=tmp_path, DRY=False, DRAFTS=drafts, QUALITY="", GATED=feedback.re.compile(r"$^"), fb=feedback,
        read=lambda p: pathlib.Path(p).read_text() if pathlib.Path(p).exists() else "",
        status_file=lambda r: r / "STATUS.tsv", landed_file=lambda r: r / "landed.txt",
        fb_brief_keys=lambda r: {}, swarm=lambda *a: (0, ""), fb_pick_rows=lambda r, b: [], draft_slot=lambda: False,
        fb_draft_text=lambda p: "", add_brief=lambda name, text: True, fb_set=lambda r, k, **kw: None,
        fb_landed=lambda r, k: (False, ""), fb_note=lambda *a: None, todo=lambda *a: "added",
        land_ready=types.SimpleNamespace(post_bus=lambda summary, key, **kw: posted.append((summary, key, kw)) or True),
        said_done=lambda tid: False, flag=lambda st, text: None,
    )
    monkeypatch.setattr(feedback.config, "role", lambda key: "co-orch" if key == "coordinator" else "")
    feedback.feedback({}, env=env)
    assert any("needs a person" in s for s, k, kw in posted), posted
