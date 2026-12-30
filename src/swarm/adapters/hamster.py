"""Hamster: one prompt to a remote agent through `swarm hamster`. It gets the diff of a review; for a build it may use its own sandbox."""
import pathlib, re, sys

from swarm.boxes import hamster as remote
from swarm.core.tools import Done, Tool

CLOSING = re.compile(r"^hamster: wall=([\d.]+)s spent=\$([\d.]+) balance=\$([\d.]+) model=(\S+)(?: tool_calls=(\d+))?(?: tokens=in=(\d+))?(?: out=(\d+))?(?: tokens=out=(\d+))?(?: tokens~est=(\d+))?(?: prompt_bytes=(\d+) answer_bytes=(\d+))?\s*$", re.M)
NO_CHECKOUT = "Independent review of a swarm branch; the diff follows. You have no checkout, git or test runner: do not look for them, judge from the diff.\n\n"


def closing(text):
    """The last `hamster: wall=.. spent=$.. balance=$.. model=..` line: with a tool count, measured reply tokens or a brief/answer-byte estimate when it has them."""
    found = CLOSING.findall(text or "")
    if not found: return None
    wall, spent, balance, model, calls, tin, tout, toutonly, est, pb, ab = found[-1]
    out = dict(wall_s=float(wall), cost_usd=float(spent), balance_usd=float(balance), model_res=model, tool_calls=int(calls) if calls else None,
               est_in=int(pb) // 4 if pb else None, est_out=int(ab) // 4 if ab else None)
    if tin or tout or toutonly: out.update(tokens_in=int(tin) if tin else None, tokens_out=int(tout or toutonly) if tout or toutonly else None)
    if est: out["tokens_est"] = int(est)
    return out


class Hamster(Tool):
    program = "-"   # it runs through `swarm hamster`: nothing to install here
    checkout = False
    sign_in = box_login = retry_errors = log_usage = delivers = True
    diff_max, log_exposes = "HAMSTER_MAX", "cost/wall/model"
    box_program = "/tmp/swarm-hamster.py"
    box_runtime = str(pathlib.Path(remote.__file__))

    def command(self, job):
        text, diff = job.prompt, job.diff() if job.review else None
        if job.review and diff is None:   # the range may have changed since the claim; without a diff this lane can only answer "no checkout"
            if over := job.diff_over(): raise Done("subq_over", str(over))
            if job.no_diff(): raise Done("ok", "no-change")
        if diff is not None: text = f"{NO_CHECKOUT}{text}\n\nDIFF:\n{diff}{job.review_rules}"
        where = ["--sandbox"] if job.lane.get("sandbox") and job.build and job.public() else ["--edit"] if job.opts.get("edit") else []
        if job.on_box: return ["python3", self.box_program, "--limit", str(job.limit - 60), *where, text]
        return [sys.executable, job.swarm, self.name, "--limit", str(job.limit - 60), *where, text]

    def ask(self, job):
        return [sys.executable, job.swarm, self.name, "--limit", str(job.limit), job.prompt]

    def connected(self, cwd):
        return bool(remote.connected(cwd))

    def edit_files(self, brief, cwd):
        return remote.files(brief, cwd)

    def own_boxes(self, lane):
        return self.name

    def usage(self, text):
        h = closing(text); out = {}
        if not h: return out
        if h["cost_usd"] > 0: out["cost_usd"] = h["cost_usd"]
        if h["model_res"]: out["model_res"] = h["model_res"]
        if h["tool_calls"] is not None: out["tool_calls"] = h["tool_calls"]
        if h.get("tokens_in") is not None or h.get("tokens_out") is not None: out.update(tokens_in=h.get("tokens_in"), tokens_out=h.get("tokens_out"))
        elif h.get("tokens_est") is not None: out["tokens_est"] = h["tokens_est"]
        if h["est_in"] is not None:   # never in the token columns: its own steps are hidden, so this is far below what it used
            out["note"] = f"estimated text only in={h['est_in']} out={h['est_out']}"
        return out

    def failure(self, rc, text):
        if rc == 0: return None
        tail = text[-3000:]
        if code := next((c for c in ("model_call_unavailable", "model_reply_empty") if re.search(r'"code"\s*:\s*"' + c + '"', tail)), None): return code
        if m := re.search(r"^hamster: HTTP ([1-5][0-9]{2})\b", tail, re.M): return "http_" + m[1]
        if "hamster: refused: balance is empty" in tail: return "credit_floor"
        if rc == 124: return "timeout"
        if re.search(r"^hamster: ask .* ended input_required:", tail, re.M): return "input_required"
        return "unclassified"
