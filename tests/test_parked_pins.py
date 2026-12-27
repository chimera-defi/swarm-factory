"""A pin the runner never re-lanes (keep_pins: always, pinned_only) on a lane parked at cap 0 is named by swarm status."""
import os, time

from swarm import cli
from swarm.core import history


def test_parked_hard_pins_are_named(tmp_path):
    (tmp_path / "queue").mkdir()
    for name, lane, age in (("dev", "devin", 900), ("only", "solo", 900), ("moves", "other", 900), ("fresh", "devin", 60), ("free", "any", 900)):
        p = tmp_path / "queue" / f"{name}.md"
        p.write_text(f"cwd: /tmp\nlane: {lane}\ndo it\n")
        os.utime(p, (time.time() - age,) * 2)
    lanes = {"devin": {"cap": 0, "keep_pins": "always"}, "solo": {"cap": 0, "pinned_only": True}, "other": {"cap": 0}}
    got = cli.parked_pins({"lanes": lanes}, root=tmp_path)
    assert [(i, lane) for i, lane, _ in got] == [("dev", "devin"), ("only", "solo")]
    assert cli.parked_pins({"lanes": {k: {**v, "cap": 1} for k, v in lanes.items()}}, root=tmp_path) == []


def test_a_guard_failure_written_twice_counts_once():
    row = lambda ev: ["t", "fw", "job", ev]
    rows = [row("start"), row("fail priv-report-in-diff"), row("fail priv-report-in-diff")]
    assert history.counts(rows, "fw")["fail"] == 1
    assert history.counts(rows + rows, "fw")["fail"] == 2, "a second run counts again"


def test_zero_cap_reason_is_current(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path, raising=False)
    (tmp_path / "POOL_TUNE.tsv").write_text("at\tlane\tfrom\tto\treason\nt1\tfw\t3\t0\told reason\nt2\tfw\t0\t2\tback\n")
    assert cli.lane_why("fw", {"cap": 0}, bounds=[0, 8]) == "cap 0"
    assert cli.lane_why("fw", {"cap": 0}, bounds=[0, 0]) == "off (bounds 0)"
