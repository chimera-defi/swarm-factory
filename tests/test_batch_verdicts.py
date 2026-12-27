"""A review waiting inside a batch is not queued again."""
from swarm.app import runner
run = runner()


def test_a_review_waiting_in_a_batch_is_not_queued_again(tmp_path, monkeypatch):
    for d in ("queue", "taken", "done", "out"): (tmp_path / d).mkdir()
    for k in ("QUEUE", "TAKEN", "DONE", "OUT"): monkeypatch.setattr(run, k, tmp_path / k.lower())
    monkeypatch.setattr(run, "ROOT", tmp_path)
    assert not run.review_exists("a-1")
    (tmp_path / "queue" / "rvb-x-1.md").write_text("cwd: /x\nlane: any\nRanges\n## 1. rv-a-1 (a..b)\ntext\n\n## 2. rv-b-1 (a..c)\n")
    assert run.review_exists("a-1") and run.review_exists("b-1") and not run.review_exists("a")
    (tmp_path / "queue" / "rvb-x-1.md").rename(tmp_path / "taken" / "rvb-x-1.md")
    assert run.review_exists("a-1")
