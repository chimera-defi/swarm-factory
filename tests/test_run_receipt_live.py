"""Live structured JSON receipt emission from run._emit_receipt -> out/<job>.json."""
import json
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from swarm.app import runner
run = runner()
from swarm.core.receipt import receipt_path


def test_emit_receipt_writes_structured_json(tmp_path):
    now = time.time()
    task = {
        "id": "demo-receipt-1",
        "model_eff": "deepseek-v4.1-flash",
        "box_id": "box-123",
        "head_sha": "abc1234",
        "frame": "build-good",
        "tree": ("/repo", "/wt", "lane/demo-receipt-1-swarm", "base999"),
    }
    run._emit_receipt("fireworks", task, "ok", "commits=1", now - 10, now, "demo.log", out_dir=tmp_path)
    p = receipt_path(tmp_path, "demo-receipt-1")
    assert p.exists()
    rec = json.loads(p.read_text())
    assert rec["task"] == "demo-receipt-1"
    assert rec["lane"] == "fireworks"
    assert rec["model_used"] == "deepseek-v4.1-flash"
    assert rec["where"] == "box"
    assert rec["box_id"] == "box-123"
    assert rec["base_sha"] == "base999"
    assert rec["head_sha"] == "abc1234"
    assert rec["rc"] == 0 and rec["result"] == "ok" and rec["cause"] == ""


def test_emit_receipt_classifies_failure_and_never_raises(tmp_path):
    now = time.time()
    run._emit_receipt("fireworks", {"id": "demo-fail-1"}, "fail rc=1", "429 rate limit exceeded", now - 5, now, "f.log", out_dir=tmp_path)
    rec = json.loads(receipt_path(tmp_path, "demo-fail-1").read_text())
    assert rec["rc"] == 1
    assert rec["cause"] != ""


def test_reviewed_receipt_scrubs_verdict_secrets(tmp_path):
    now = time.time()
    secret = f"sk-live-{'abcdefgh'}12345678"
    run._emit_receipt("fireworks", {"id": "demo-review-1"}, "reviewed", f"VERDICT: land key={secret}", now - 5, now, "r.log", out_dir=tmp_path)
    rec = json.loads(receipt_path(tmp_path, "demo-review-1").read_text())
    assert "VERDICT: land" in rec["verdict"]
    assert secret not in rec["verdict"]


def test_receipt_names_the_branch_commit_and_its_files(tmp_path):
    """A job's result is on its branch (a box job's worktree may be gone); the receipt says which commit and files."""
    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main"); git("commit", "-q", "--allow-empty", "-m", "base"); base = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "lane/x-swarm"); (tmp_path / "a.txt").write_text("a"); git("add", "a.txt"); git("commit", "-q", "-m", "work")
    tip = git("rev-parse", "HEAD"); git("checkout", "-q", "main")
    task = {"id": "x", "tree": (str(tmp_path), "/gone", "lane/x-swarm", base)}
    run._emit_receipt("fireworks", task, "ok", "commits=1", time.time(), time.time(), "x.log", out_dir=tmp_path / "out")
    rec = json.loads(receipt_path(tmp_path / "out", "x").read_text())
    assert (rec["head_sha"], rec["files_changed"]) == (tip, ["a.txt"])


def test_scrub_removes_whole_keys_and_keeps_words(monkeypatch):
    """A key a job prints never reaches a log or a report; an ordinary word always does."""
    monkeypatch.setattr(run, "pool_key", lambda L: L["key"])
    monkeypatch.setattr(run.pools, "pool_key", lambda L: L["key"])
    monkeypatch.setitem(run.R, "lanes", {"a": {"key": "local"}, "b": {"key": f"zz-{'0123456789'}abcdef"}})
    begin, end = ("-----%s RSA PRIVATE KEY-----" % w for w in ("BEGIN", "END"))
    out = run.scrub(f"local main zz-0123456789abcdef\n{begin}\nMIIbody\nmore\n{end}\nafter\n{begin}\nMIIcut")
    assert out.startswith("local main ***\n") and "\nafter\n" in out
    assert "MII" not in out and "more" not in out
