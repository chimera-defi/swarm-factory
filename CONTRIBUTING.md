# Contributing

1. Open an issue first for anything larger than a fix.
2. Set up: `uv sync --frozen`. You need Linux, git, [uv](https://docs.astral.sh/uv/) and [gitleaks](https://github.com/gitleaks/gitleaks).
3. For a bug, write the failing test first. Put it in the existing test file of that module.
4. Run the tests: `uv run --frozen pytest -q`, or one file while you work.
5. Send a pull request that does one thing. Say what changed, why, and the command that shows it works.

## House rules

- [The architecture page](docs/ARCHITECTURE.md) lists every module, its public interface and what it may import. A test reads it, so change the row with the code.
- A new choice is a row in `src/swarm/core/settings.py` with a neutral default. Then paste the output of `swarm config --reference` into [the reference](docs/REFERENCE.md). Do not read the config file anywhere else.
- Behaviour follows a lane's settings, never its name.
- No private values in code, tests or docs: no address, host, person, session, account or private repo. In tests use `192.0.2.1`, `example.com` and `repo-a`.
- No runtime dependencies.

`SWARM_REQUIRE_EXPORT_GATE=1 uv run --frozen pytest -q tests/test_export_public.py::test_export_head_is_clean` runs the check for private values on your last commit. CI runs it too.
