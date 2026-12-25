"""Flat compatibility shim: routing's config, quota, privacy and probe code moved into swarm.core/swarm.adapters.
File: $SWARM_ROUTING, else $CRSS_HOME/routing.json (CRSS_HOME defaults to ~/.config/crss); a bad file falls back to its newest good backup."""
import swarm_paths  # noqa: F401  (puts src/swarm on sys.path)
from swarm.core import config, quota, privacy, secrets as _secrets
from swarm.adapters import probe
from swarm.core.flat import forward

config.PATH = config._INIT_PATH = config._env_path()
forward(globals(), probe, privacy, quota, config)


def _providers_report():
    from swarm.addons import reports   # the rows' owner
    return reports


privacy.configure(load=lambda: load(), path=lambda: PATH)
probe.configure(quota=quota, load=lambda: load(), lane_held=lane_held, db="telemetry.db",
                providers=_providers_report)
