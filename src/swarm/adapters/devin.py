"""Devin CLI. The user's lanes for it may bill its own models or, with gateway `devinclaude`, a separate Claude plan."""
import json, re

from swarm.core.tools import Tool

PLAN_OUT = re.compile(r"out[_ -]of[_ -]quota|billing[_ -]restricted|(?:daily )?usage quota has been exhausted|quota has been exhausted", re.I)
COLUMNS = {"input_tokens": "tokens_in", "output_tokens": "tokens_out", "cache_read": "tok_cache_read", "cache_write": "tok_cache_write"}


def printed(text):
    """Usage fields a log prints (a JSON usage object, or key=value tokens, tool_calls and tps); {} when none."""
    out = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("{") and "usage" in s:
            try: d = json.loads(s)
            except ValueError: continue
            u = d.get("usage") if isinstance(d.get("usage"), dict) else d
            for k, names in (("input_tokens", ("input_tokens", "prompt_tokens")), ("output_tokens", ("output_tokens", "completion_tokens")),
                             ("cache_read", ("cache_read_input_tokens", "cache_read_tokens")), ("cache_write", ("cache_creation_input_tokens", "cache_write_tokens")),
                             ("tool_calls", ("tool_calls",)), ("tps", ("tps", "tokens_per_s")), ("cost_usd", ("cost_usd", "costUSD"))):
                for n in names:
                    if isinstance(u.get(n), (int, float)) and not isinstance(u.get(n), bool):
                        out.setdefault(k, float(u[n]) if k in ("tps", "cost_usd") else int(u[n])); break
        if m := re.search(r"\btokens?\s+in=(\d+)\s+out=(\d+)(?:.*?\b(?:tps|tok/s)=([\d.]+))?", s):
            out.setdefault("input_tokens", int(m[1])); out.setdefault("output_tokens", int(m[2]))
            if m[3]: out.setdefault("tps", float(m[3]))
        for key, pat in (("input_tokens", r"\b(?:input_tokens|tokens_in|tokens_in_fresh)=(\d+)"), ("output_tokens", r"\b(?:output_tokens|tokens_out)=(\d+)"),
                         ("tool_calls", r"\btool_calls=(\d+)"), ("tps", r"\b(?:tps|tok/s)=([\d.]+)"), ("cost_usd", r"\b(?:cost_usd|spent_usd)=([\d.]+)")):
            if m := re.search(pat, s, re.I): out.setdefault(key, float(m[1]) if key in ("tps", "cost_usd") else int(m[1]))
    return out


class Devin(Tool):
    sign_in = needs_repo = box_overflow = silent = rate_wait = plan_stop = log_usage = effort_in_model = True
    box_login = False   # Devin stays on this host: never copy its sign-in to a box

    def command(self, job):
        """Its models are those of the lane's trailer_by_model: a brief may pick one; a review takes light_model."""
        asked = job.opts.get("model", "")
        job.model = asked if asked in job.lane.get("trailer_by_model", {}) else job.review and job.lane.get("light_model") or job.lane["model"]
        job.env["DEVIN_DELEGATE_TIMEOUT"] = str(int(job.limit))
        return [job.bin, "--model", job.model, "--respect-workspace-trust", "false", "--permission-mode", "dangerous", "-p", "--", job.prompt]

    def usage(self, text):
        u = printed(text); out = {COLUMNS.get(k, k): v for k, v in u.items()}
        if "tokens_in" in out: out["tok_in_fresh"] = out["tokens_in"]
        if "tokens_out" in out: out["tok_output"] = out["tokens_out"]
        return out

    def warning(self, text):
        return "rejected-tools" if "warning: rejected a tool call" in text else ""

    def plan_out(self, line):
        return bool(PLAN_OUT.search(line or ""))

    def own_boxes(self, lane):
        return "" if lane.get("gateway") == "devinclaude" else "devin"

    def quota_marker(self, lane, model):
        if lane.get("gateway") == "devinclaude": return "devin_claude_quota.json"
        return "" if str(model or "").startswith("claude-") else "devin_quota.json"
