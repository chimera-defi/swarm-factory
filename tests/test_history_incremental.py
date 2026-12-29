"""core.history incremental STATUS.tsv reader: append, torn line, rewrite, truncation, new inode, no reparse.

Run: python3 -m pytest tests/test_history_incremental.py -q
"""
import os
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[1]
for _p in (str(REPO / "src"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from swarm.core import history as H  # noqa: E402

FOLD = H._fold_states
LINE = "2026-12-28T10:00Z\t{lane}\t{job}\t{status}\tdetail"


@pytest.fixture(autouse=True)
def clear_history_caches():
    H._CACHE.clear(); H._FOLDS.clear()
    yield
    H._CACHE.clear(); H._FOLDS.clear()


def _text(path):
    return pathlib.Path(path).read_bytes().decode("utf-8", errors="replace")


def _expect_rows(path):
    return [r.raw for r in (H.parse_line(t) for t in _text(path).splitlines()) if r is not None]


def _expect_states(path):
    out = {}
    FOLD(out, _text(path))
    return out


def _check(path):
    assert [r.raw for r in H.rows(path)] == _expect_rows(path)
    assert H.state_map(path) == _expect_states(path)


def _write(path, text, mtime=None):
    path = pathlib.Path(path)
    path.write_bytes(text.encode())
    if mtime is not None:
        os.utime(path, ns=(mtime, mtime))
    return path


def test_append_is_seen_and_folds_only_the_new_bytes(tmp_path, monkeypatch):
    p = _write(tmp_path / "STATUS.tsv", "".join(LINE.format(lane=f"l{i % 3}", job=f"j{i}", status="ok") + "\n" for i in range(500)))
    _check(p)
    new = LINE.format(lane="l9", job="new", status="fail") + "\n"
    seen = {"rows": [], "states": []}
    real_rows, real_states = H._fold_rows, H._fold_states
    monkeypatch.setattr(H, "_fold_rows", lambda acc, text: (text and seen["rows"].append(text), real_rows(acc, text))[1])
    monkeypatch.setattr(H, "_fold_states", lambda out, text: (text and seen["states"].append(text), real_states(out, text))[1])
    with open(p, "a") as fh: fh.write(new)
    _check(p)
    assert seen == {"rows": [new], "states": [new]}
    assert H.rows(p)[-1].job_id == "new" and H.state_map(p)[("new", "l9")] == "fail"
    seen["rows"].clear(); seen["states"].clear()
    second = LINE.format(lane="l8", job="second", status="ok") + "\n"
    with open(p, "a") as fh: fh.write(second)
    _check(p)
    assert seen == {"rows": [second], "states": [second]}


def test_append_does_not_reparse_old_lines(tmp_path, monkeypatch):
    p = _write(tmp_path / "STATUS.tsv", "".join(LINE.format(lane="a", job=f"j{i}", status="ok") + "\n" for i in range(500)))
    H.rows(p)
    real_line, seen = H._line, []
    monkeypatch.setattr(H, "_line", lambda text: (seen.append(text), real_line(text))[1])
    new = LINE.format(lane="a", job="new", status="fail") + "\n"
    with open(p, "a") as fh: fh.write(new)
    assert H.rows(p)[-1].job_id == "new"
    assert seen == [new.rstrip("\n")]


def test_torn_line_is_returned_then_completed_without_caching(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", "2026-12-28T10:00Z\ta\tj1\tok\tx\n2026-12-28T10:01Z\ta\tj2\tfa")
    _check(p)
    assert H.rows(p)[-1].job_id == "j2" and H.state_map(p)[("j2", "a")] == "fa"
    with open(p, "a") as fh: fh.write("il\tx\n")
    _check(p)
    assert H.rows(p)[-1].status == "fail" and H.state_map(p)[("j2", "a")] == "fail"


def test_rewrite_of_same_size_is_parsed_in_full(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", LINE.format(lane="a", job="j1", status="ok") + "\n", mtime=10**18)
    _check(p)
    _write(p, LINE.format(lane="a", job="j1", status="zz") + "\n", mtime=2 * 10**18)
    assert len(p.read_bytes()) == len((LINE.format(lane="a", job="j1", status="ok") + "\n").encode())
    _check(p)
    assert H.state_map(p)[("j1", "a")] == "zz"


def test_truncation_is_parsed_in_full(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", "".join(LINE.format(lane="a", job=f"j{i}", status="ok") + "\n" for i in range(20)))
    _check(p)
    _write(p, LINE.format(lane="b", job="only", status="reviewed") + "\n")
    _check(p)
    assert [r.job_id for r in H.rows(p)] == ["only"]


def test_new_inode_with_grown_size_is_parsed_in_full(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", LINE.format(lane="a", job="j1", status="ok") + "\n")
    _check(p)
    other = _write(tmp_path / "new.tsv", LINE.format(lane="a", job="j1", status="fail") + "\n" + LINE.format(lane="a", job="j2", status="ok") + "\n")
    os.replace(other, p)
    _check(p)
    assert H.state_map(p)[("j1", "a")] == "fail" and len(H.rows(p)) == 2


def test_changed_tail_with_grown_size_is_parsed_in_full(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", LINE.format(lane="a", job="j1", status="ok") + "\n")
    _check(p)
    _write(p, LINE.format(lane="a", job="jX", status="ok") + "\n" + LINE.format(lane="a", job="j2", status="ok") + "\n")
    _check(p)
    assert [r.job_id for r in H.rows(p)] == ["jX", "j2"]


def test_missing_file_is_empty(tmp_path):
    p = tmp_path / "none.tsv"
    assert H.rows(p) == [] and H.state_map(p) == {}


def test_rows_returns_copies_not_the_cache(tmp_path):
    p = _write(tmp_path / "STATUS.tsv", LINE.format(lane="a", job="j1", status="ok") + "\n")
    H.rows(p).clear(); H.state_map(p).clear()
    _check(p)


def test_rewrite_with_restored_mtime_and_same_size_is_parsed_in_full(tmp_path):
    stamp = 10**18
    p = _write(tmp_path / "STATUS.tsv", LINE.format(lane="a", job="j1", status="ok") + "\n", mtime=stamp)
    _check(p)
    seen = p.stat().st_ctime_ns
    while p.stat().st_ctime_ns == seen:  # coarse kernel timestamps: two writes in one tick share a ctime
        _write(p, LINE.format(lane="a", job="j1", status="no") + "\n", mtime=stamp)
    _check(p)
    assert H.state_map(p)[("j1", "a")] == "no" and H.rows(p)[-1].status == "no"


def test_larger_rewrite_matching_cached_suffix_is_not_treated_as_append(tmp_path):
    old = LINE.format(lane="a", job="j0", status="ok") + "\n" + "".join(
        LINE.format(lane="a", job=f"j{i}", status="ok") + "\n" for i in range(1, 8))
    p = _write(tmp_path / "STATUS.tsv", old)
    _check(p)
    new = LINE.format(lane="a", job="j0", status="no") + "\n" + old.split("\n", 1)[1] + LINE.format(lane="a", job="new", status="ok") + "\n"
    assert len(new) > len(old) and old.encode()[-64:-1] in new.encode()
    _write(p, new)
    _check(p)
    assert H.state_map(p)[("j0", "a")] == "no" and H.rows(p)[0].status == "no"
    assert ("new", "a") in H.state_map(p)
