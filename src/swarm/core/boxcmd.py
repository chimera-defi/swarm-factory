"""The test command as a box runs it: `python3 -m pytest` rewritten to uv, which sees the synced .venv; no swarm imports."""
import pathlib, re

def _uv_pytest(wt):   # pytest under uv, the cwd on sys.path; --frozen needs a lockfile, --isolated resolves without writing one
    unlocked = (pathlib.Path(wt) / "pyproject.toml").is_file() and not (pathlib.Path(wt) / "uv.lock").is_file()
    return f"uv run {'--isolated' if unlocked else '--frozen'} --with pytest python -m pytest"

def box_cmd(cmd, wt):
    """The command as a box runs it: its system python3 has no pytest and does not see the synced .venv, uv sees both. The config stays here."""
    return re.sub(r"^python3 -m pytest\b", _uv_pytest(wt), cmd)
