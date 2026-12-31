"""Grok CLI. It uses the account's own model."""
from swarm.core.tools import Tool


class Grok(Tool):
    install = "npm install -g @xai-official/grok"
    needs_model = False
    sign_in = box_login = rate_wait = asks = True

    def command(self, job):
        return [job.bin, "-p", job.prompt, "--cwd", job.cwd, "--always-approve", "--no-subagents"]
