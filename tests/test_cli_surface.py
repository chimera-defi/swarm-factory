"""Snapshot the CLI surface (top-level help and command/subcommand names): a refactor may move wiring but must not change what `swarm` offers."""
import pathlib

import pytest

from swarm import cli

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def test_help_snapshot(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr("sys.argv", ["swarm", "--help"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert capsys.readouterr().out == (FIXTURES / "cli_help.txt").read_text()


def test_alias_snapshot():
    lines = []
    for row in cli.COMMANDS:
        names, help, fn, args, *opts = row
        for n in names.split():
            lines.append(f"cmd\t{n}\t{fn.__name__}")
        if opts and "sub" in opts[0]:
            for sn, _ in opts[0]["sub"]:
                lines.append(f"sub\t{names.split()[0]}\t{sn}")
    lines.sort()
    assert "\n".join(lines) + "\n" == (FIXTURES / "cli_aliases.txt").read_text()
