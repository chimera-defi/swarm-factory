"""swarm status skips a queue brief that vanishes between the directory listing and the read."""
from types import SimpleNamespace
import pathlib

from swarm import cli


def test_status_skips_a_vanished_queue_brief(tmp_path, monkeypatch, capsys):
    (tmp_path / "queue").mkdir()
    (tmp_path / "queue" / "gone.md").write_text("cwd: /tmp\nlane: free\nx\n")
    (tmp_path / "queue" / "stay.md").write_text("cwd: /tmp\nlane: free\nx\n")
    real_read = pathlib.Path.read_text

    def read_text(self, *a, **k):
        if self.name == "gone.md":
            raise FileNotFoundError(self)
        return real_read(self, *a, **k)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr(cli, "ROOT", tmp_path, raising=False)
    monkeypatch.setattr(cli, "load", lambda: {"lanes": {"free": {"cap": 1}}, "bounds": {}}, raising=False)
    monkeypatch.setattr(cli, "status_rows", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(cli, "running_by_lane", lambda conf: {"free": 0}, raising=False)
    monkeypatch.setattr(cli, "sh", lambda *a: "", raising=False)
    monkeypatch.setattr(cli, "host_hold_line", lambda *a: "", raising=False)
    monkeypatch.setattr(cli, "queue_waits_line", lambda *a: "", raising=False)
    monkeypatch.setattr(cli, "status_counts", lambda rows, lane: {"ok": 0, "stop": 0, "fail": 0, "requeue": 0}, raising=False)
    monkeypatch.setattr(cli, "lane_why", lambda *a, **k: "", raising=False)
    monkeypatch.setattr(cli, "ready_rows", lambda root: [], raising=False)
    monkeypatch.setattr(cli, "pinned_stalls", lambda *a: [], raising=False)
    monkeypatch.setattr(cli, "parked_pins", lambda *a: [], raising=False)
    monkeypatch.setattr(cli, "restart_ages", lambda rows: [], raising=False)
    monkeypatch.setattr(cli, "resumed_attempts", lambda rows: 0, raising=False)
    monkeypatch.setattr(cli, "sr", SimpleNamespace(saved_work_disk=lambda root: "", failure_causes_line=lambda root: ""), raising=False)
    monkeypatch.setattr(cli, "feed", SimpleNamespace(status_line=lambda R, ROOT: ""), raising=False)
    monkeypatch.setattr(cli, "fb", SimpleNamespace(feedback_line=lambda ROOT: ""), raising=False)
    monkeypatch.setattr(cli, "routing", SimpleNamespace(boost_line=lambda v: "", lane_held=lambda *a: False), raising=False)
    monkeypatch.setattr(cli, "hooks", SimpleNamespace(merge_train=SimpleNamespace(status_line=lambda *a: "")), raising=False)
    cli.cmd_status(SimpleNamespace(ids=None, json=False, all=False))
    out = capsys.readouterr().out
    assert out.startswith("queue 1 (free 1)  load ")
