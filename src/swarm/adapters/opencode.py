"""OpenCode: runs any model of any provider that core/pools.py sets up."""
import re

from swarm.core.tools import Tool


def run_args(model, variant=None):
    """Arguments after the program, for a run on this host or in a box; a fixed title saves a model call."""
    if variant and not re.fullmatch(r"[a-z0-9-]+", str(variant)): raise ValueError("unsafe opencode variant")
    return ["run", "--auto", "--title", "swarm job", "-m", model, *(["--variant", variant] if variant else [])]


class OpenCode(Tool):
    install = "npm install -g opencode-ai"
    any_model = any_review = retry_errors = asks = True

    def command(self, job):
        job.env.update(OPENCODE_DISABLE_CLAUDE_CODE="1",   # the orchestrators' own rules and skills are not a worker's: 11k tokens on every step
                       OPENCODE_PRINT_LOGS="1", OPENCODE_LOG_LEVEL="ERROR")
        if job.batch:   # the 2.x canary: its own program and prompt line
            prompt = job.prompt if job.batch["prompt"] in job.prompt else job.prompt.rstrip("\n") + "\n\n" + job.batch["prompt"]
            model = job.model if str(job.model).endswith("#low") else f"{job.model}#low"
            return [str(job.batch["bin"]), "run", "--standalone", "--auto", "--format", "json", "-m", model, prompt]
        args = run_args(job.model, job.variant)
        if job.json_log: args[1:1] = ["--format", "json"]
        return [job.bin, *args, "--dir", job.cwd, job.prompt]
