"""Persistent research track over the existing swarm queue and frames.

State lives in ``<ROOT>/research``: one JSON ledger holds the questions, their measurable objectives,
the lineage edges between briefs/candidates/receipts and the convergence back-off clocks, and a few
readable artifacts (MAP.md, LEDGER.md, HILL_CLIMB.md, SEAL.md) are rendered from it.  Brief fitting is
thin: a solution-only clean-reset relay, AFnF arm briefs that reuse the configured frames, and a plateau
referee.  No new scheduler or paradigm is introduced; the existing queue, worktrees, receipts, frames
and ``ops_loop`` convergence schedule do the work.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
from typing import Any, Iterable

from swarm.core import paths, settings
from swarm.core import prompt as _prompt

VERSION = 1
DIRNAME = "research"
QID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
DEFAULT_PATIENCE = 2
DEFAULT_MIN_DELTA = 0.0


def _now(at: Any = None) -> str:
    if isinstance(at, str) and at:
        return at
    if isinstance(at, (int, float)):
        return dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def research_dir(root=None) -> pathlib.Path:
    return pathlib.Path(root or paths.ROOT) / DIRNAME


def ledger_path(root=None) -> pathlib.Path:
    return research_dir(root) / "ledger.json"


def _empty(**extra) -> dict:
    out = {"version": VERSION, "track": "research", "questions": {}, "lineage": [], "loops": {}}
    out.update(extra)
    return out


def load_ledger(root=None) -> dict:
    """Read the persistent ledger; a missing or unreadable file is an empty ledger."""
    p = ledger_path(root)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    data.setdefault("version", VERSION)
    data.setdefault("track", "research")
    data.setdefault("questions", {})
    data.setdefault("lineage", [])
    data.setdefault("loops", {})
    if not isinstance(data["questions"], dict):
        data["questions"] = {}
    if not isinstance(data["lineage"], list):
        data["lineage"] = []
    if not isinstance(data["loops"], dict):
        data["loops"] = {}
    return data


def save_ledger(root, ledger: dict) -> pathlib.Path:
    """Write the ledger atomically (tmp beside path, then replace)."""
    p = ledger_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    tmp.replace(p)
    return p


def _question(ledger: dict, qid: str) -> dict:
    try:
        return ledger["questions"][qid]
    except KeyError:
        raise KeyError(f"unknown research question {qid!r}")


def new_question(root, qid: str, question: str, objective: str, *, metric: str = "score",
                 direction: str = "max", baseline: float | None = None,
                 patience: int = DEFAULT_PATIENCE, min_delta: float = DEFAULT_MIN_DELTA, at=None) -> dict:
    """Add one open research question with its measurable objective to the ledger."""
    qid = str(qid or "").strip()
    if not QID_RE.fullmatch(qid):
        raise ValueError(f"bad question id {qid!r}: use [a-z0-9][a-z0-9_-]*")
    if not str(question or "").strip():
        raise ValueError("question is required")
    if not str(objective or "").strip():
        raise ValueError("objective is required")
    if direction not in ("max", "min"):
        raise ValueError(f"--direction must be max or min, got {direction!r}")
    if baseline is not None:
        baseline = float(baseline)
    ledger = load_ledger(root)
    if qid in ledger["questions"]:
        raise ValueError(f"research question {qid!r} already exists")
    rec = {"id": qid, "question": str(question).strip(), "objective": str(objective).strip(),
           "metric": str(metric or "score"), "direction": direction, "baseline": baseline,
           "status": "open", "created": _now(at), "rounds": [],
           "plateau": {"best": baseline, "best_round": None, "stagnant_rounds": 0,
                       "plateau": False, "patience": max(1, int(patience)), "min_delta": max(0.0, float(min_delta))},
           "lineage": []}
    ledger["questions"][qid] = rec
    save_ledger(root, ledger)
    return rec


def lineage(root, qid: str, *, brief: str, kind: str, parent: str = "", sha: str = "",
            round_no: int | None = None, artifact: str = "", objective: str = "", at=None) -> dict:
    """Append one lineage edge to the ledger and attach it to the question."""
    ledger = load_ledger(root)
    q = _question(ledger, qid)
    edge = {"question": qid, "kind": kind, "brief": brief, "parent": parent, "sha": sha,
            "round": round_no, "artifact": artifact, "objective": objective, "at": _now(at)}
    ledger["lineage"].append(edge)
    q.setdefault("lineage", []).append(edge)
    save_ledger(root, ledger)
    return edge


def _score_value(item) -> float | None:
    if isinstance(item, dict):
        item = item.get("score")
    if item is None or isinstance(item, bool):
        return None
    try:
        return float(item)
    except (TypeError, ValueError):
        return None


def plateau_referee(scores: Iterable, *, direction: str = "max", patience: int = DEFAULT_PATIENCE,
                    min_delta: float = DEFAULT_MIN_DELTA, baseline: float | None = None) -> dict:
    """Decide whether the latest rounds have plateaued.

    A round improves when it beats the incumbent best by more than ``min_delta`` (in ``direction``).
    ``patience`` consecutive non-improving scored rounds declare a plateau.  Returns the best score,
    best round index (0-based), improvement of the latest round, stagnant streak and the decision."""
    vals = [_score_value(x) for x in scores]
    vals = [v for v in vals if v is not None]
    sign = -1.0 if str(direction).lower() in ("min", "minimize", "lower") else 1.0
    patience = max(1, int(patience))
    min_delta = max(0.0, float(min_delta))
    best = baseline
    best_idx = -1
    stagnant = 0
    gain = None
    for i, v in enumerate(vals):
        if best is None:
            best, best_idx, stagnant = v, i, 0
            if i == len(vals) - 1:
                gain = 0.0
            continue
        step_gain = (v - best) * sign
        if i == len(vals) - 1:
            gain = step_gain
        if step_gain > min_delta:
            best, best_idx, stagnant = v, i, 0
        else:
            stagnant += 1
    latest = vals[-1] if vals else None
    plateau = bool(vals) and stagnant >= patience
    reason = (f"best {best} with {stagnant} stagnant round(s)" if vals
              else "no scored rounds yet")
    if plateau:
        reason = f"plateau: {stagnant} stagnant round(s), best {best}"
    return {"plateau": plateau, "best": best, "best_index": best_idx, "latest": latest,
            "improvement": gain, "stagnant_rounds": stagnant, "patience": patience,
            "min_delta": min_delta, "direction": "min" if sign < 0 else "max",
            "rounds": len(vals), "reason": reason}


def _header(cwd: str, lane: str, extra: list[tuple[str, str]] | None = None) -> str:
    lines = [f"cwd: {cwd}", f"lane: {settings.effective_lane(lane or 'any')}"]
    for k, v in extra or []:
        if v not in (None, ""):
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def _apply_frame(text: str, task_id: str, kind: str, lane: str, frame_name: str | None = None) -> tuple[str, str | None]:
    """Reuse the swarm's configured frame for an arm brief body; returns (text, lever name)."""
    try:
        opts = {"frame": frame_name} if frame_name else None
        return _prompt.wrap(task_id, text, kind, lane or "any", opts=opts)
    except Exception:
        return text, None


def relay_brief(root, qid: str, round_no: int = 1, *, cwd: str, lane: str = "any", solution: str = "",
                objective: str | None = None, check: str = "", output: str = "", timeout: int | None = None,
                by: str = "research", task_id: str | None = None, frame: str | None = None) -> str:
    """Build a clean-reset, solution-only relay brief for one question round.

    Only the question, objective and incumbent solution text cross the relay; no prior transcript or
    hidden reasoning is accepted as an argument, so a fresh worktree/model starts clean.
    """
    q = _question(load_ledger(root), qid)
    obj = objective if objective is not None else q["objective"]
    tid = task_id or f"{settings.get('research.id_prefix')}{qid}-r{int(round_no)}-relay"
    extra = [("by", by), ("campaign", f"research-{qid}"), ("pri", "6")]
    if check:
        extra.append(("check", check))
    if output:
        extra.append(("output", output))
    if timeout:
        extra.append(("timeout", str(int(timeout))))
    if frame:
        extra.append(("frame", frame))
    body = (
        f"Research track relay {qid} round {int(round_no)} (solution-only, clean reset).\n\n"
        f"Question: {q['question']}\nObjective: {obj}\nMetric: {q.get('metric') or 'score'} ({q.get('direction') or 'max'})\n\n"
        "Incumbent solution (solution only; prior reasoning is deliberately not carried):\n"
        f"{solution.strip() or 'None yet: produce the first candidate solution.'}\n\n"
        "Work only from the question, objective and incumbent solution above. Do not ask for or reconstruct earlier "
        "transcripts or hidden reasoning. Produce the complete candidate solution, verify it against the objective, "
        "and finish with exactly one result line:\n"
        f"RESEARCH_RESULT: qid={qid} round={int(round_no)} score=<number or NA> artifact=<path or none>\n"
    )
    return _header(cwd, lane, extra) + "\n" + body


def arm_brief(root, qid: str, round_no: int = 1, *, arm: str, cwd: str, lane: str = "any",
              idea: str = "", objective: str | None = None, frame_name: str = "build",
              check: str = "", output: str = "", by: str = "research") -> str:
    """Build one AFnF idea-basin arm brief, reusing the configured build frame."""
    q = _question(load_ledger(root), qid)
    arm = str(arm or "").strip()
    if not arm:
        raise ValueError("arm name is required")
    obj = objective if objective is not None else q["objective"]
    tid = f"{settings.get('research.id_prefix')}{qid}-r{int(round_no)}-arm-{arm}"
    extra = [("by", by), ("campaign", f"research-{qid}"), ("pri", "6")]
    if check:
        extra.append(("check", check))
    if output:
        extra.append(("output", output))
    body = (
        f"AFnF idea-basin arm {arm} for research question {qid} round {int(round_no)}.\n\n"
        f"Question: {q['question']}\nObjective: {obj}\n"
        f"Arm hypothesis: {idea.strip() or arm}\n\n"
        "Explore this one arm as an independent candidate solution. Keep the arm's result separable so it can be "
        "scored against the objective and compared with the other arms. End with:\n"
        f"RESEARCH_RESULT: qid={qid} round={int(round_no)} arm={arm} score=<number or NA> artifact=<path or none>\n"
    )
    body, _lever = _apply_frame(body, tid, "build", lane, frame_name)
    return _header(cwd, lane, extra) + "\n" + body


def arm_briefs(root, qid: str, round_no: int = 1, *, ideas, cwd: str, lane: str = "any",
               frame_name: str = "build", **kw) -> dict[str, str]:
    """Map arm name -> AFnF arm brief text for a list of (name, idea) pairs, idea strings, or dict."""
    arms: dict[str, str] = {}
    items = ideas.items() if isinstance(ideas, dict) else (ideas or [])
    for i, item in enumerate(items, 1):
        if isinstance(item, (tuple, list)) and len(item) == 2:
            name, idea = item
        elif isinstance(item, dict):
            name = item.get("arm") or item.get("name") or f"a{i}"
            idea = item.get("idea") or item.get("hypothesis") or ""
        else:
            name, idea = f"a{i}", str(item)
        arms[str(name)] = arm_brief(root, qid, round_no, arm=str(name), cwd=cwd, lane=lane,
                                    idea=str(idea), frame_name=frame_name, **kw)
    return arms


def _thresholds(q, patience, min_delta):
    plat = q.get("plateau") or {}
    return (int(plat.get("patience", DEFAULT_PATIENCE) if patience is None else patience),
            float(plat.get("min_delta", DEFAULT_MIN_DELTA) if min_delta is None else min_delta))


def referee_brief(root, qid: str, round_no: int = 1, *, cwd: str, lane: str = "any",
                  candidates: str = "", objective: str | None = None, patience: int | None = None,
                  min_delta: float | None = None, check: str = "", output: str = "",
                  by: str = "research") -> str:
    """Build a plateau-referee brief that scores the round's candidates against the objective."""
    q = _question(load_ledger(root), qid)
    patience, min_delta = _thresholds(q, patience, min_delta)
    obj = objective if objective is not None else q["objective"]
    tid = f"{settings.get('research.id_prefix')}{qid}-r{int(round_no)}-referee"
    extra = [("by", by), ("campaign", f"research-{qid}"), ("pri", "6")]
    if check:
        extra.append(("check", check))
    if output:
        extra.append(("output", output))
    body = (
        f"Plateau referee for research question {qid} round {int(round_no)}.\n\n"
        f"Question: {q['question']}\nObjective: {obj}\nMetric: {q.get('metric') or 'score'} ({q.get('direction') or 'max'})\n"
        f"Plateau rule: patience={int(patience)}, min_delta={float(min_delta)}\n\n"
        "Candidates (solution artifacts only):\n"
        f"{candidates.strip() or 'Use the completed relay/arm results for this round.'}\n\n"
        "Score every candidate against the objective with an explicit number, keep the best, and state whether "
        "the round improved on the incumbent by more than min_delta or stalled toward a plateau. "
        "Do not invent numbers from missing artifacts. End with:\n"
        f"PLATEAU_REFEREE: qid={qid} round={int(round_no)} score=<best number or NA> plateau=<yes|no> reason=<one line>\n"
    )
    body, _lever = _apply_frame(body, tid, "build", lane, "build")
    return _header(cwd, lane, extra) + "\n" + body


def record_round(root, qid: str, *, score, objective: str | None = None, relay_brief: str = "",
                 receipt: str = "", outcome: str = "", artifact: str = "", arm: str = "",
                 patience: int | None = None, min_delta: float | None = None, at=None) -> dict:
    """Record one relay/arm/referee round: objective, score, receipt, outcome and the plateau decision."""
    ledger = load_ledger(root)
    q = _question(ledger, qid)
    patience, min_delta = _thresholds(q, patience, min_delta)
    n = len(q.get("rounds") or []) + 1
    val = _score_value(score)
    obj = objective if objective is not None else q.get("objective")
    rec = {"round": n, "at": _now(at), "objective": obj, "score": val, "relay_brief": relay_brief,
           "receipt": receipt, "outcome": outcome, "artifact": artifact, "arm": arm}
    rounds = q.setdefault("rounds", [])
    scores = [_score_value(r) for r in rounds] + [val]
    ref = plateau_referee(scores, direction=q.get("direction", "max"), patience=patience,
                          min_delta=min_delta, baseline=q.get("baseline"))
    rec["plateau"] = ref
    rounds.append(rec)
    q["plateau"] = {**ref, "patience": patience, "min_delta": min_delta}
    edge = {"question": qid, "kind": "round", "brief": relay_brief, "parent": arm or "",
            "sha": str(receipt or ""), "round": n, "artifact": artifact, "objective": obj, "at": rec["at"]}
    ledger["lineage"].append(edge)
    q.setdefault("lineage", []).append(edge)
    q["status"] = "plateau" if ref["plateau"] else "active"
    rec["status"] = q["status"]
    save_ledger(root, ledger)
    return rec


def backoff(ledger: dict, qid: str, outcome: str | None = None, now: float | None = None,
            detail: str = "") -> dict:
    """Advance one research question's convergence back-off on the swarm's existing loop schedule.

    outcome uses the ops_loop vocabulary: ``find`` resets to 3 h, ``empty`` steps out (3 h -> 30 d),
    ``pending`` holds the step and ``error`` leaves it unchanged.
    """
    from swarm.core import queue as _queue
    key = f"research:{qid}"
    due = _queue.loop_due(ledger, key, outcome, now, detail)
    rec = ledger["loops"][key]
    step = max(0, min(int(rec.get("step", 0)), len(_queue.LOOP_STEPS_H) - 1))
    return {"key": key, "due": due, "interval_h": _queue.LOOP_STEPS_H[step],
            "step": step, "outcome": rec.get("outcome", ""), "reset_by": rec.get("reset_by", "")}


def backoff_round(root, qid: str, outcome: str | None = None, now: float | None = None,
                  detail: str = "") -> dict:
    ledger = load_ledger(root)
    _question(ledger, qid)
    res = backoff(ledger, qid, outcome, now, detail)
    save_ledger(root, ledger)
    return res


def converge(root, qid: str, outcome: str | None = None, now: float | None = None,
             detail: str = "") -> dict:
    """Alias for backoff_round kept for the converge.py wiring described in the research track."""
    return backoff_round(root, qid, outcome, now, detail)


def render_ledger(ledger: dict) -> str:
    lines = ["# Research ledger", ""]
    qs = ledger.get("questions") or {}
    if not qs:
        lines.append("No research questions yet.")
    for qid, q in sorted(qs.items()):
        lines += [f"## {qid}", f"Question: {q.get('question')}", f"Objective: {q.get('objective')}",
                  f"Status: {q.get('status')}  Metric: {q.get('metric')} ({q.get('direction')})",
                  f"Rounds: {len(q.get('rounds') or [])}", ""]
        for r in q.get("rounds") or []:
            lines.append(f"- r{r.get('round')}: score={r.get('score')} outcome={r.get('outcome') or '-'} "
                         f"receipt={r.get('receipt') or '-'} plateau={bool((r.get('plateau') or {}).get('plateau'))}")
        if q.get("rounds"):
            lines.append("")
    if ledger.get("lineage"):
        lines += ["## Lineage", ""]
        for e in ledger["lineage"]:
            lines.append(f"- {e.get('at')} {e.get('question')} {e.get('kind')} "
                         f"brief={e.get('brief') or '-'} parent={e.get('parent') or '-'} sha={e.get('sha') or '-'}")
    return "\n".join(lines).rstrip() + "\n"


def map_doc(ledger: dict) -> str:
    lines = ["# Research map", "", "Thin overlays on the existing swarm; no separate researcher paradigm.", ""]
    for qid, q in sorted((ledger.get("questions") or {}).items()):
        lines += [f"## {qid}: {q.get('question')}", f"- Objective: {q.get('objective')}",
                  f"- State: {q.get('status')} ({len(q.get('rounds') or [])} round(s))",
                  f"- Relay prefix: {settings.get('research.id_prefix')}{qid}- (solution-only clean reset)",
                  "- Inputs: issue/repo, AFnF idea basin arms, prior best solution artifact only", ""]
    return "\n".join(lines).rstrip() + "\n"


def hill_climb_doc(ledger: dict) -> str:
    lines = ["# Hill climb", ""]
    for qid, q in sorted((ledger.get("questions") or {}).items()):
        p = q.get("plateau") or {}
        lines += [f"## {qid}", f"- Direction: {q.get('direction')}  best: {p.get('best')}  "
                  f"stagnant: {p.get('stagnant_rounds', 0)}  plateau: {bool(p.get('plateau'))}",
                  f"- Objective: {q.get('objective')}", ""]
        for r in q.get("rounds") or []:
            lines.append(f"  - r{r.get('round')}: {r.get('score')} ({r.get('outcome') or '-'})")
    if len(lines) == 2:
        lines.append("No scored rounds yet.")
    return "\n".join(lines).rstrip() + "\n"


def seal_doc(ledger: dict) -> str:
    lines = ["# Seal", "", "Evidence that bounds the research track: objectives, receipts and outcomes.", ""]
    for qid, q in sorted((ledger.get("questions") or {}).items()):
        for r in q.get("rounds") or []:
            lines.append(f"- {qid} r{r.get('round')}: objective={r.get('objective')} receipt={r.get('receipt') or '-'} "
                         f"outcome={r.get('outcome') or '-'} score={r.get('score')}")
    if len(lines) == 4:
        lines.append("No completed rounds yet.")
    return "\n".join(lines).rstrip() + "\n"


def write_artifacts(root, qid: str | None = None) -> dict[str, pathlib.Path]:
    """Write the readable MAP/LEDGER/HILL_CLIMB/SEAL artifacts for the track (or one question)."""
    ledger = load_ledger(root)
    if qid is not None:
        _question(ledger, qid)
        view = {**ledger, "questions": {qid: ledger["questions"][qid]},
                "lineage": [e for e in ledger.get("lineage", []) if e.get("question") == qid]}
    else:
        view = ledger
    d = research_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, text in (("MAP.md", map_doc(view)), ("LEDGER.md", render_ledger(view)),
                       ("HILL_CLIMB.md", hill_climb_doc(view)), ("SEAL.md", seal_doc(view))):
        p = d / name
        p.write_text(text)
        out[name] = p
    return out


def status(root=None, qid: str | None = None) -> str:
    ledger = load_ledger(root)
    if qid:
        q = _question(ledger, qid)
        return (f"{qid}: {q.get('status')} rounds={len(q.get('rounds') or [])} "
                f"best={(q.get('plateau') or {}).get('best')} plateau={bool((q.get('plateau') or {}).get('plateau'))}\n"
                f"question: {q.get('question')}\nobjective: {q.get('objective')}")
    return render_ledger(ledger)


def cli(a, root=None) -> str:
    """Handle `swarm research ACTION ...`; returns text to print."""
    root = pathlib.Path(getattr(a, "root", None) or root or paths.ROOT)
    act = getattr(a, "action", "status")
    args = list(getattr(a, "args", None) or [])
    if act == "status":
        return status(root, args[0] if args else None)
    if act == "init":
        d = research_dir(root)
        d.mkdir(parents=True, exist_ok=True)
        save_ledger(root, load_ledger(root))
        write_artifacts(root)
        return f"research track ready in {d}"
    if act == "new":
        if not args:
            raise SystemExit("research new: need QID")
        qid = args[0]
        question = getattr(a, "question", None) or (args[1] if len(args) > 1 else "")
        objective = getattr(a, "objective", None) or ""
        baseline = getattr(a, "baseline", None)
        rec = new_question(root, qid, question, objective, metric=getattr(a, "metric", None) or "score",
                           direction=getattr(a, "direction", None) or "max", baseline=baseline)
        write_artifacts(root)
        return f"{qid}: {rec['status']} ({rec['direction']} {rec['metric']})"
    if act in ("relay", "arms", "referee"):
        if not args:
            raise SystemExit(f"research {act}: need QID")
        qid = args[0]
        repo = getattr(a, "repo", None) or str(pathlib.Path.cwd())
        lane = getattr(a, "lane", None) or "any"
        rnd = int(getattr(a, "round", None) or 1)
        if act == "relay":
            sol = ""
            if getattr(a, "solution_file", None):
                sol = pathlib.Path(a.solution_file).read_text()
            text = relay_brief(root, qid, rnd, cwd=repo, lane=lane, solution=sol,
                               frame=getattr(a, "frame", None))
            if getattr(a, "out", None):
                p = pathlib.Path(a.out)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
                return f"wrote {p}"
            return text
        if act == "arms":
            ideas = [x.strip() for x in (getattr(a, "ideas", None) or "a1,a2").split(",") if x.strip()]
            out_dir = pathlib.Path(getattr(a, "out_dir", None) or (research_dir(root) / "briefs"))
            out_dir.mkdir(parents=True, exist_ok=True)
            texts = arm_briefs(root, qid, rnd, ideas=ideas, cwd=repo, lane=lane,
                               frame_name=getattr(a, "frame", None) or "build")
            written = []
            for arm, text in texts.items():
                p = out_dir / f"{settings.get('research.id_prefix')}{qid}-r{rnd}-arm-{arm}.md"
                p.write_text(text)
                written.append(str(p))
            return "\n".join(written)
        text = referee_brief(root, qid, rnd, cwd=repo, lane=lane)
        if getattr(a, "out", None):
            p = pathlib.Path(a.out)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            return f"wrote {p}"
        return text
    if act in ("score", "round"):
        if len(args) < 2:
            raise SystemExit(f"research {act}: need QID VALUE")
        qid, value = args[0], args[1]
        if _score_value(value) is None:
            raise SystemExit(f"research {act}: VALUE must be a number, got {value!r}")
        rec = record_round(root, qid, score=value, objective=getattr(a, "objective", None),
                           relay_brief=getattr(a, "brief", None) or "", receipt=getattr(a, "receipt", None) or "",
                           outcome=getattr(a, "outcome", None) or "", artifact=getattr(a, "artifact", None) or "",
                           arm=getattr(a, "arm", None) or "")
        write_artifacts(root)
        p = rec["plateau"]
        return (f"{qid} r{rec['round']}: score={rec['score']} outcome={rec['outcome'] or '-'} "
                f"best={p['best']} plateau={p['plateau']} ({p['reason']})")
    if act == "backoff":
        if not args:
            raise SystemExit("research backoff: need QID")
        res = backoff_round(root, args[0], outcome=getattr(a, "outcome", None) or None)
        return f"{res['key']}: due in {res['interval_h']:g}h (step {res['step']}, {res['outcome'] or '-'})"
    if act == "artifacts":
        qid = args[0] if args else None
        out = write_artifacts(root, qid)
        return "\n".join(str(p) for p in out.values())
    raise SystemExit(f"research: unknown action {act}")
