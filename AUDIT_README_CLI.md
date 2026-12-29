# README vs CLI audit

Verdict: PASS — no README-named command or flag is missing from the CLI.

Findings: none.

Evidence:
- README:30-31 `doctor`, `--install`, `--dry-run`, `--all` — src/swarm/commands/__init__.py:74 (doctor row).
- README:94-97 `add`, `top`, `status`, `train` — src/swarm/commands/__init__.py:41 (add), :31 (top), :24 (status), :59 (train).
- README:113 `hamster --sandbox` — src/swarm/boxes/hamster.py:453-458.
- README:132 `pulse` — src/swarm/commands/__init__.py:29 (pulse/now).
- README:161-162 `uv sync`/`uv run` are install/test instructions, not CLI commands.

Test run: `uv run --frozen pytest -q tests/test_cli_surface.py tests/test_box_hamster.py -p no:cacheprovider` (12 passed).
Not run: full suite, network/provider calls, or a live `swarm hamster --sandbox` (no Hamster login on this host).
No code changed; this report is the only addition.
