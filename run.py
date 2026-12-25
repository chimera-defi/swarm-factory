#!/usr/bin/env python3
"""Compatibility name for the runner, now swarm.core.runner: `import run` answers with the live, wired runner.
The service starts `swarm run`; this file goes when nothing imports `run`."""
import swarm_cli

r = swarm_cli.script().runner()   # wire() puts the runner in sys.modules["run"], which is what an importer gets

if __name__ == "__main__":
    r.reexec_uv(__file__)
    r.main()
