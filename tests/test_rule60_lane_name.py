"""rule-60 duty: lane-state names must not match; tool call evidence still does."""
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (REPO / "DUE.tsv").exists(), reason="DUE.tsv is this installation's own duty list; the public copy has none")


def rule60_command():
    row = None
    for line in (REPO / "DUE.tsv").read_text().splitlines():
        if line.startswith("#"):
            continue
        cells = line.split("\t")
        if len(cells) >= 4 and cells[2] == "rule-60":
            row = cells[3]
    assert row, "rule-60 row not found in DUE.tsv"
    return row


def duty_names():
    m = re.search(r'pat = re\.compile\(r"([^|"]+)\|([^"]+)"', rule60_command())
    assert m, "rule-60 names not found in DUE.tsv"
    return m.group(1), m.group(2)   # tool, lane


def run_duty(home):
    env = dict(os.environ)
    env["HOME"] = str(home)
    return subprocess.run(
        ["bash", "-c", rule60_command()], env=env, capture_output=True, text=True, timeout=120
    ).stdout


def sandbox(tmp_path, name):
    home = tmp_path / name
    (home / ".config").mkdir(parents=True)
    (home / ".local" / "bin").mkdir(parents=True)
    return home


def touch_recent(path):
    os.utime(path, (time.time(), time.time()))


def test_lane_state_names_do_not_match(tmp_path):
    tool, lane = duty_names()
    home = sandbox(tmp_path, "h1")
    name = f"swarm-{lane}-pair-1223.suggested"
    state = home / name
    state.write_bytes(b"pair-1223:ok\n")  # suggest-hook state, no call evidence
    touch_recent(state)
    out = run_duty(home)
    assert name not in out
    assert "rule 60" not in out, out


def test_state_file_naming_the_lane_still_does_not_match(tmp_path):
    tool, lane = duty_names()
    home = sandbox(tmp_path, "h2")
    name = f"swarm-{lane}-evals-1224.lock"
    state = home / name
    state.write_text(f"swarm-{lane}-evals-1224\n")
    touch_recent(state)
    out = run_duty(home)
    assert name not in out
    assert "rule 60" not in out, out


def test_real_tool_call_log_still_matches(tmp_path):
    tool, lane = duty_names()
    home = sandbox(tmp_path, "h3")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = home / f"{lane}_calls.log"
    log.write_text(f"{stamp} {tool} call model={lane} slot=1\n")
    touch_recent(log)
    out = run_duty(home)
    assert log.name in out, out


def test_real_tool_named_log_still_matches(tmp_path):
    tool, lane = duty_names()
    home = sandbox(tmp_path, "h4")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = home / f"{tool}-slot.log"
    log.write_text(f"{stamp} {tool} slot call\n")
    touch_recent(log)
    out = run_duty(home)
    assert log.name in out, out
