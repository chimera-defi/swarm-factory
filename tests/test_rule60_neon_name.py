"""rule-60 duty: neon lane-state names must not match; agy/Neon call evidence still does."""
import os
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


def test_neon_lane_state_names_do_not_match(tmp_path):
    home = sandbox(tmp_path, "h1")
    state = home / "swarm-neon-pair-1223.suggested"
    state.write_bytes(b"pair-1223:ok\n")  # suggest-hook state, no call evidence
    touch_recent(state)
    out = run_duty(home)
    assert "swarm-neon-pair-1223.suggested" not in out
    assert "rule 60" not in out, out


def test_neon_state_file_naming_the_lane_still_does_not_match(tmp_path):
    home = sandbox(tmp_path, "h2")
    state = home / "swarm-neon-evals-1224.lock"
    state.write_text("swarm-neon-evals-1224\n")
    touch_recent(state)
    out = run_duty(home)
    assert "swarm-neon-evals-1224.lock" not in out
    assert "rule 60" not in out, out


def test_real_neon_call_log_still_matches(tmp_path):
    home = sandbox(tmp_path, "h3")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = home / "neon_calls.log"
    log.write_text(f"{stamp} agy call model=neon slot=1\n")
    touch_recent(log)
    out = run_duty(home)
    assert "neon_calls.log" in out, out


def test_real_agy_named_log_still_matches(tmp_path):
    home = sandbox(tmp_path, "h4")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log = home / "agy-slot.log"
    log.write_text(f"{stamp} agy slot call\n")
    touch_recent(log)
    out = run_duty(home)
    assert "agy-slot.log" in out, out
