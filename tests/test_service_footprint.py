"""Runner loop footprint: STATUS appends count only new bytes, history hashes the prefix streamed, train.json is
parsed per stat, and queued review scans reuse their git answers instead of asking per lane per pass.
Hermetic: temp state root, repo and fresh modules; no live state.
Run: uv run --frozen python -m pytest tests/test_service_footprint.py -q -p no:cacheprovider
"""
import json
import os
import pathlib
import time

from conftest import lane, mkrepo, git


def test_status_append_counts_lines_without_rereading_the_ledger(tmp_path, monkeypatch):
    from swarm.core import state_store as ss
    root = tmp_path / "root"; (root / "out").mkdir(parents=True)
    (root / "STATUS.tsv").write_text("".join(
        f"2026-12-28T10:00Z\tlane{i % 3}\tjob-{i}\tok\tdetail {i}\n" for i in range(5000)))
    ss.append_status(root, "2026-12-28T10:01Z\ta\twarm\tstart\t-")   # first call migrates the ledger
    reads, real_read = [], pathlib.Path.read_text
    def read_text(self, *a, **kw):
        if self.name == "STATUS.tsv": reads.append(self)
        return real_read(self, *a, **kw)
    monkeypatch.setattr(pathlib.Path, "read_text", read_text)
    for i in range(20):
        ss.append_status(root, f"2026-12-28T10:01Z\ta\tnew-{i}\tstart\t-")
    assert len(reads) == 0, f"20 appends read the whole STATUS.tsv {len(reads)} times"
    con = ss.open_store(ss.store_path(root))
    try:
        keys = [r[0] for r in con.execute("SELECT idempotency_key FROM job_events WHERE job_id='new-19'")]
    finally:
        con.close()
    raw19 = "2026-12-28T10:01Z\ta\tnew-19\tstart\t-"
    assert keys == [ss._status_key(5020, raw19)], keys


def test_history_append_hashes_the_prefix_in_chunks_and_folds_only_new_bytes(tmp_path, monkeypatch):
    from swarm.core import history as H
    H._CACHE.clear(); H._FOLDS.clear()
    p = tmp_path / "STATUS.tsv"
    p.write_text("".join(f"2026-12-28T10:00Z\ta\tj{i}\tok\tx\n" for i in range(400)))
    assert len(H.rows(p)) == 400
    chunks = []
    real = H._prefix_digest
    def traced(fh, length):
        h, got = real(fh, length)
        chunks.append(got)
        return h, got
    monkeypatch.setattr(H, "_DIGEST_CHUNK", 32)
    monkeypatch.setattr(H, "_prefix_digest", traced)
    old_len = p.stat().st_size
    new = "2026-12-28T10:01Z\ta\tjnew\tok\tx\n"
    with open(p, "a") as fh: fh.write(new)
    rows = H.rows(p)
    assert rows[-1].job_id == "jnew" and len(rows) == 401 and chunks == [old_len]


def test_train_rows_is_parsed_once_per_file_stat(tmp_path, monkeypatch):
    from swarm.core.landing import state as LS
    LS._TRAIN_ROWS.clear()
    tp = tmp_path / "train.json"
    tp.write_text(json.dumps({"branches": {"lane/a-swarm": {"state": "tested", "repo": "/r"}}}))
    calls, real = [], LS.json_read
    monkeypatch.setattr(LS, "json_read", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    for _ in range(10): assert LS.train_rows(tmp_path) == {"lane/a-swarm": {"state": "tested", "repo": "/r"}}
    assert len(calls) == 1
    tp.write_text(json.dumps({"branches": {"lane/b-swarm": {"state": "merged", "repo": "/r"}}}))
    st = tp.stat(); os.utime(tp, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert list(LS.train_rows(tmp_path)) == ["lane/b-swarm"] and len(calls) == 2


def test_rv_commit_and_rv_no_diff_are_asked_once_while_fresh(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a", only="build")})
    r = st.load("run")
    from swarm.core import claim
    claim._RV_COMMITS.clear(); claim._RV_DIFF_RECENT.clear()
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/rv0-swarm")
    (repo / "x.txt").write_text("x\n"); git(repo, "add", "x.txt"); git(repo, "commit", "-qm", "x")
    tip = git(repo, "rev-parse", "lane/rv0-swarm").strip()
    calls, real = [], r.git
    monkeypatch.setattr(r, "git", lambda cwd, *a: (calls.append(a), real(cwd, *a))[1])
    for _ in range(10): assert claim._rv_commit(str(repo), "lane/rv0-swarm") == tip
    assert sum(1 for a in calls if a[:1] == ("rev-parse",) and "--verify" in a) == 1
    body = "review of commits main..HEAD\n"
    diffs, real_run = [], claim.subprocess.run
    def run(cmd, *a, **k):
        if cmd[:1] == ["git"] and "diff" in cmd: diffs.append(cmd)
        return real_run(cmd, *a, **k)
    monkeypatch.setattr(claim.subprocess, "run", run)
    for _ in range(10): assert claim.rv_no_diff(str(repo), body, "HEAD") is False
    assert len(diffs) == 1


def test_queued_review_scan_git_calls_do_not_repeat_per_pass(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a", only="build")})
    r = st.load("run")
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/rv0-swarm")
    (repo / "x.txt").write_text("x\n"); git(repo, "add", "x.txt"); git(repo, "commit", "-qm", "x")
    git(repo, "checkout", "-q", "main")
    for i in range(20):
        f = st.root / "queue" / f"rv-fix{i}.md"
        f.write_text(f"cwd: {repo}\nlane: any\nreview of commits main..lane/rv0-swarm\n")
        os.utime(f, (time.time() - 60,) * 2)
    from swarm.core.landing import state as LS
    calls, real = [], LS.run_git
    monkeypatch.setattr(LS, "run_git", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    assert r.take("a") is None
    calls.clear()
    assert r.take("a") is None
    assert len(calls) == 0, f"an unchanged review scan repeated {len(calls)} git calls on the next pass"


def test_skip_key_asks_git_refs_once_until_a_ref_moves(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    r = st.load("run")
    from swarm.core import reviews
    reviews._SKIP.clear(); reviews._SKIP_REFS.clear(); reviews.repo_root.cache_clear()
    repo = mkrepo(tmp_path / "repo")
    calls, real = [], r.git
    monkeypatch.setattr(r, "git", lambda cwd, *a: (calls.append((cwd, a)), real(cwd, *a))[1])
    reviews._skip_key("fix-a", str(repo), "Fix a.txt.\n")
    calls.clear()
    reviews._skip_key("fix-b", str(repo), "Fix a.txt.\n")
    assert calls == [], f"an unchanged repo asked git {len(calls)} times for a second brief's skip key"
    (repo / "a.txt").write_text("a\n"); git(repo, "add", "a.txt"); git(repo, "commit", "-qm", "move main")
    reviews._skip_key("fix-c", str(repo), "Fix a.txt.\n")
    assert calls, "moving main must re-ask the refs"


def test_skip_key_tracks_head_branch_and_linked_worktree_moves(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    r = st.load("run")
    from swarm.core import reviews
    reviews._SKIP.clear(); reviews._SKIP_REFS.clear(); reviews.repo_root.cache_clear()
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/fix-a-swarm")
    (repo / "a.txt").write_text("a\n"); git(repo, "add", "a.txt"); git(repo, "commit", "-qm", "1")
    one = git(repo, "rev-parse", "HEAD").strip()
    assert one in reviews._skip_key("fix-a", str(repo), "Fix a.txt.\n")[4]
    (repo / "a.txt").write_text("b\n"); git(repo, "commit", "-qam", "2")
    two = git(repo, "rev-parse", "HEAD").strip()
    assert two in reviews._skip_key("fix-a", str(repo), "Fix a.txt.\n")[4]
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "lane/wt-branch", str(wt), "main")
    w1 = git(wt, "rev-parse", "HEAD").strip()
    assert w1 in reviews._skip_key("fix-wt", str(wt), "Fix.\n")[4]
    (wt / "c.txt").write_text("c\n"); git(wt, "add", "c.txt"); git(wt, "commit", "-qm", "wt")
    w2 = git(wt, "rev-parse", "HEAD").strip()
    assert w2 in reviews._skip_key("fix-wt", str(wt), "Fix.\n")[4]


def test_status_line_count_notices_an_in_place_ledger_rewrite(tmp_path):
    from swarm.core import state_store as ss
    p = tmp_path / "STATUS.tsv"
    p.write_text("a\tb\tc\td\te\n" * 100)
    assert ss._status_line_count(p) == 100
    p.write_text("x\ty\tz\tw\tv\n" * 10)              # same inode, shorter: recount
    assert ss._status_line_count(p) == 10
    p.write_text("x\ty\tz\tw\tv\n" * 5)               # same inode, same size, fewer lines
    assert ss._status_line_count(p) == 5
    p.write_text("1234567\n" * 200)                      # same inode, larger than cached, different line length
    assert ss._status_line_count(p) == 200
