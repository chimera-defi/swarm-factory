"""Codex CLI, `codex exec`. The job runs in its worktree; core closes its stdin."""
from swarm.core import settings
from swarm.core.tools import Tool


class Codex(Tool):
    install = "npm install -g @openai/codex"
    sign_in = box_login = True

    def command(self, job, sandbox="danger-full-access"):
        tier = job.lane.get("service_tier")
        return [job.bin, "exec", "-m", job.model, "-c", f"model_reasoning_effort={settings.lane(job.lane, "effort")}", *(["-c", f"service_tier={tier}"] if tier else []),
                "--sandbox", sandbox, "--skip-git-repo-check", "--", job.prompt]

    def ask(self, job):
        return self.command(job, "read-only")
