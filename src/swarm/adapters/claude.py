"""Claude Code, print mode."""
import json, os

from swarm.core import config
from swarm.core.tools import Tool


class Claude(Tool):
    install = "npm install -g @anthropic-ai/claude-code"
    sign_in = box_login = session_files = asks = True

    def command(self, job):
        return [job.bin, "-p", "--model", job.model, *(os.environ.get("SWARM_CLAUDE_ARGS") or "--dangerously-skip-permissions").split(), job.prompt]   # an install may set a stricter mode

    def ask(self, job):
        return [job.bin, "-p", "--model", job.model, "--tools", "Read", "--allowedTools", "Read", "--permission-mode", "dontAsk", job.prompt]

    def quota(self, lane):
        """The seven-day window, from the status file Claude Code's status line leaves behind (site.mailbox_usage)."""
        try: return int(json.loads(config.site_path("mailbox_usage").read_text())["rate_limits"]["seven_day"]["used_percentage"])
        except Exception: return None
