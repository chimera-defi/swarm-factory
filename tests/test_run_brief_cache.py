"""run.py keeps a thread-safe brief text/header and privacy-scan cache keyed by path, mtime_ns and size.

Hermetic: temp queue files and a fresh run module per test; no live state.
Run: uv run --frozen python -m pytest tests/test_run_brief_cache.py -q
"""
import os
import pathlib
import time

from conftest import lane


def _brief(cwd, body="Edit a.py and run its test.\n", extra=""):
    return f"cwd: {cwd}\nlane: any\n{body}{extra}"


def _count_io(run, monkeypatch, target):
    reads, scans = [], []
    real_read = pathlib.Path.read_text

    def read_text(self, *a, **kw):
        if self.resolve() == target.resolve():
            reads.append(self)
        return real_read(self, *a, **kw)

    real_scan = run.routing.privacy_scan

    def scan(text, conf=None):
        scans.append(text)
        return real_scan(text, conf)

    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    monkeypatch.setattr("swarm.core.privacy.privacy_scan", scan)
    return reads, scans


def test_cache_hit_on_unchanged_file_reads_and_scans_once(swarm_stack, tmp_path, monkeypatch):
    run = swarm_stack({"any": lane(cap=1)}).load("run")
    run._BRIEF_CACHE.clear()
    run._PRIVACY_SCAN_CACHE.clear()
    p = tmp_path / "queued.md"
    p.write_text(_brief(tmp_path, extra="contact ops@example.com\n"))
    reads, scans = _count_io(run, monkeypatch, p)

    text, headers = run._read_brief_cached(p)
    assert headers == {"cwd": str(tmp_path), "lane": "any"}
    assert run._read_brief_cached(p) == (text, headers)
    hits = run._privacy_scan_cached(p)
    assert any(name == "email" for _ln, name in hits)
    assert run._privacy_scan_cached(p) == hits
    assert len(reads) == 1, reads
    assert len(scans) == 1, scans


def test_cache_invalidates_immediately_on_content_and_mtime_change(swarm_stack, tmp_path, monkeypatch):
    run = swarm_stack({"any": lane(cap=1)}).load("run")
    run._BRIEF_CACHE.clear()
    run._PRIVACY_SCAN_CACHE.clear()
    p = tmp_path / "queued.md"
    p.write_text(_brief(tmp_path))
    reads, scans = _count_io(run, monkeypatch, p)

    assert run._read_brief_cached(p)[1]["lane"] == "any"
    assert run._privacy_scan_cached(p) == []
    assert (len(reads), len(scans)) == (1, 1)

    p.write_text(_brief(tmp_path, extra="write ~/secrets/token\n"))
    text, _headers = run._read_brief_cached(p)
    assert text.endswith("write ~/secrets/token\n")
    hits = run._privacy_scan_cached(p)
    assert any(name == "secret-path" for _ln, name in hits), hits
    assert len(reads) == 2 and len(scans) == 2, (reads, scans)

    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert run._read_brief_cached(p)[0] == text
    assert run._privacy_scan_cached(p) == hits
    assert len(reads) == 3 and len(scans) == 3, (reads, scans)


def test_50_repeated_scans_over_50_briefs_are_significantly_faster_warm(swarm_stack, tmp_path):
    run = swarm_stack({"any": lane(cap=1)}).load("run")
    briefs = []
    for i in range(50):
        p = tmp_path / f"brief-{i}.md"
        p.write_text(_brief(tmp_path, body="Edit a.py and check it with 1234567890.\n" * 12,
                            extra="contact user@example.com\n"))
        briefs.append(p)

    def cold_pass():
        run._BRIEF_CACHE.clear()
        run._PRIVACY_SCAN_CACHE.clear()
        clear = getattr(run.routing._privacy_scan, "cache_clear", None)
        if clear:
            clear()
        return [run._privacy_scan_cached(p) for p in briefs]

    start = time.perf_counter()
    for _ in range(50):
        expected = cold_pass()
    cold = time.perf_counter() - start

    cold_pass()   # populate the caches
    start = time.perf_counter()
    for _ in range(50):
        warm = [run._privacy_scan_cached(p) for p in briefs]
    warm_s = time.perf_counter() - start
    assert warm == expected
    assert warm_s < cold * 0.5, f"warm {warm_s:.4f}s vs cold {cold:.4f}s"
