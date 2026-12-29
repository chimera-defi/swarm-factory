import os

from swarm.core import paths


def test_listing_follows_the_directory_and_is_not_repeated(tmp_path, monkeypatch):
    assert paths.quota_reports(tmp_path) == []
    d = tmp_path / "reports"; d.mkdir()
    (d / "QUOTA_CHROME_a.md").write_text("a"); (d / "job.md").write_text("j")
    os.utime(d, (1, 1))
    calls, real = [], os.listdir
    monkeypatch.setattr(paths.os, "listdir", lambda p: calls.append(p) or real(p))
    for _ in range(3): assert [p.name for p in paths.quota_reports(tmp_path)] == ["QUOTA_CHROME_a.md"]
    assert len(calls) == 1
    (d / "QUOTA_CHROME_b.md").write_text("b")
    assert sorted(p.name for p in paths.quota_reports(tmp_path)) == ["QUOTA_CHROME_a.md", "QUOTA_CHROME_b.md"]
