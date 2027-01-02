"""Snapshot the CLI surface (top-level help and command/subcommand names): a refactor may move wiring but must not change what `swarm` offers."""
import json
import pathlib

import pytest

from swarm import cli

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


@pytest.mark.parametrize("flag", ["--help", "help"])
def test_help_snapshot(monkeypatch, capsys, flag):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr("sys.argv", ["swarm", flag])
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


def test_typo_suggests_command(monkeypatch):
    monkeypatch.setattr("sys.argv", ["swarm", "statuus"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert isinstance(e.value.code, str) and "did you mean 'swarm status'?" in e.value.code


def test_status_bounced_brief(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    (tmp_path / "queue").mkdir()
    cli.brief_note("bounced", "bad", "bounced (old reason)")
    cli.brief_note("bounced", "bad", "bounced (missing cwd)")
    cli.brief_note("bounced", "bad2", "bounced (other)")
    monkeypatch.setattr("sys.argv", ["swarm", "status", "bad", "unknown"])
    cli.main()
    assert capsys.readouterr().out.splitlines() == ["bad: bounced (missing cwd)", "unknown: no STATUS row"]
    monkeypatch.setattr(cli, "queue_eta", lambda tid: "queued")
    cli.main()
    assert "bad: queued" in capsys.readouterr().out


def test_help_verb_matches_its_own_help(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.setattr("sys.argv", ["swarm", "status", "--help"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    want = capsys.readouterr().out
    assert e.value.code == 0
    monkeypatch.setattr("sys.argv", ["swarm", "help", "status"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    assert capsys.readouterr().out == want


def test_drop_help_says_plain_words_are_recorded_as_operator_reason(monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr("sys.argv", ["swarm", "drop", "--help"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "plain words are recorded as 'operator: <reason>'" in out


def test_a_bad_passthrough_type_does_not_hide_config_check(tmp_path, monkeypatch, capsys):
    cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "examples/routing.example.json").read_text())
    cfg["site"]["passthrough"] = []
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("SWARM_ROUTING", str(path))
    monkeypatch.setattr("sys.argv", ["swarm", "config", "--check"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 1
    out = capsys.readouterr()
    assert "site.passthrough: must be an object (got list)" in out.out
    assert "Traceback" not in out.err


def test_a_bad_passthrough_entry_does_not_crash_dispatch(tmp_path, monkeypatch, capsys):
    cfg = json.loads((pathlib.Path(__file__).resolve().parents[1] / "examples/routing.example.json").read_text())
    cfg["site"]["passthrough"] = {"tickets": 5}
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("SWARM_ROUTING", str(path))
    monkeypatch.setattr("sys.argv", ["swarm", "tickets"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert isinstance(e.value.code, str) and "site.passthrough" in e.value.code
    out = capsys.readouterr()
    assert "Traceback" not in out.err
