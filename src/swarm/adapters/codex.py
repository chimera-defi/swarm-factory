"""Codex CLI, `codex exec`. The job runs in its worktree; core closes its stdin."""
import sys

from swarm.core import settings
from swarm.core.tools import Tool


class Codex(Tool):
    install = "npm install -g @openai/codex"
    sign_in = box_login = True

    def command(self, job, sandbox="danger-full-access"):
        tier = job.lane.get("service_tier")
        effort = settings.lane(job.lane, "effort")
        model = job.model or ""
        if model != "gpt-6.3-astra" or effort != "medium" or "sol" in model.lower():
            print(f"warning: rule 36 codex call model={model!r} effort={effort!r}; standing order gpt-6.3-astra on medium, never low or high, never sol", file=sys.stderr)
        return [job.bin, "exec", "-m", job.model, "-c", f"model_reasoning_effort={effort}", *(["-c", f"service_tier={tier}"] if tier else []),
                "--sandbox", sandbox, "--skip-git-repo-check", "--", job.prompt]

    def ask(self, job):
        return self.command(job, "read-only")
