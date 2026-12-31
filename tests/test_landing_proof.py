"""core.landing.proof: git proof kinds, the landed.txt lock, the refusal audit log
and the parsing edge cases, all against temporary git repos and state."""
import os
import pathlib
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from swarm.core.landing import proof as P

ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=ENV).stdout.strip()


def mkrepo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo


def test_landed_file_path_and_set_reads_whitespace(tmp_path):
    assert P.landed_file(tmp_path) == pathlib.Path(tmp_path) / "landed.txt"
    assert P.landed_set(tmp_path) == set()   # a missing file is the empty set, never an error
    P.landed_file(tmp_path).write_text("lane/a-swarm\nlane/b-swarm\tlane/c-swarm\n")
    assert P.landed_set(tmp_path) == {"lane/a-swarm", "lane/b-swarm", "lane/c-swarm"}


def test_landed_lock_serializes_writers(tmp_path):
    order = []
    entered, release = threading.Event(), threading.Event()

    def holder():
        with P.landed_lock(tmp_path):
            order.append("first-in")
            entered.set()
            release.wait(5)
            order.append("first-out")

    def waiter():
        entered.wait(5)
        with P.landed_lock(tmp_path):
            order.append("second-in")

    a, b = threading.Thread(target=holder), threading.Thread(target=waiter)
    a.start(), b.start()
    assert entered.wait(5)
    time.sleep(0.2)
    assert order == ["first-in"]   # the second writer is still blocked
    release.set()
    a.join(5), b.join(5)
    assert order == ["first-in", "first-out", "second-in"]
    assert (pathlib.Path(tmp_path) / ".landed.lock").exists()


def test_log_no_landed_is_once_per_branch_and_reason(tmp_path):
    P.log_no_landed(tmp_path, "lane/x-swarm", "not-ancestor")
    P.log_no_landed(tmp_path, "lane/x-swarm", "not-ancestor")   # duplicate suppressed
    P.log_no_landed(tmp_path, "lane/x-swarm", "empty")          # a different reason still writes
    text = (tmp_path / "LANDED_PROOF.log").read_text()
    assert text.count("lane/x-swarm\tno-change, not landed\tnot-ancestor") == 1
    assert text.count("lane/x-swarm\tno-change, not landed\tempty") == 1
    assert text.count("lane/x-swarm") == 2
    assert text.endswith("\n") and "T" in text and "Z" in text


def test_git_proof_evidence_kinds(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    git(repo, "branch", "lane/empty-swarm")   # never advanced past creation

    git(repo, "checkout", "-qb", "lane/work-swarm")
    (repo / "b").write_text("b\n"); git(repo, "add", "b"); git(repo, "commit", "-qm", "work")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge work", "lane/work-swarm")

    git(repo, "checkout", "-qb", "lane/ff-swarm", "main")
    (repo / "c").write_text("c\n"); git(repo, "add", "c"); git(repo, "commit", "-qm", "ff")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--ff-only", "-q", "lane/ff-swarm")

    git(repo, "checkout", "-qb", "lane/ahead-swarm", "main~2")
    (repo / "d").write_text("d\n"); git(repo, "add", "d"); git(repo, "commit", "-qm", "ahead")
    git(repo, "checkout", "-q", "main")

    status = tmp_path / "STATUS.tsv"
    status.write_text("00:00Z\tfw\tempty\tok\tcommits=1\n")   # a commits=1 row never saves an empty branch
    assert P.landed_proof(repo, "lane/empty-swarm", "main", status) == (False, "empty")
    assert P.landed_proof(repo, "lane/work-swarm", "main", status) == (True, "merge-parent")
    assert P.landed_proof(repo, "lane/ff-swarm", "main", status) == (True, "own-commits")
    assert P.landed_proof(repo, "lane/ahead-swarm", "main", status) == (False, "not-ancestor")
    assert P.landed_proof(repo, "lane/missing-swarm", "main", status) == (False, "no-branch")
    assert P.landed_proof(repo, "lane/work-swarm", "", status) == (False, "missing input")
    assert P.landed_proof(repo, "lane/work-swarm", "nope", status) == (False, "no-main")


def test_an_octopus_later_parent_is_not_a_second_parent(tmp_path):
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "lane/second-swarm")
    (repo / "s").write_text("s\n"); git(repo, "add", "s"); git(repo, "commit", "-qm", "second")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "lane/third-swarm")
    (repo / "t").write_text("t\n"); git(repo, "add", "t"); git(repo, "commit", "-qm", "third")
    git(repo, "checkout", "-q", "main")
    (repo / "m").write_text("m\n"); git(repo, "add", "m"); git(repo, "commit", "-qm", "main moves")
    git(repo, "merge", "-q", "-m", "octopus", "lane/second-swarm", "lane/third-swarm")
    main = git(repo, "rev-parse", "main")
    parents = git(repo, "rev-list", "-1", "--parents", "main").split()
    assert len(parents) == 4   # merge, first parent, second parent, one later parent
    second, later = parents[2], parents[3]
    assert second in P._merge_second_parents(str(repo), main)
    assert later not in P._merge_second_parents(str(repo), main)
    assert P._merge_parent_map(str(repo), main)[second]
    assert P._merge_parent_map(str(repo), main)[later]


def test_status_commits_is_the_evidence_for_a_fast_forward(tmp_path):
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "lane/status-swarm")
    (repo / "s").write_text("s\n"); git(repo, "add", "s"); git(repo, "commit", "-qm", "status")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--ff-only", "-q", "lane/status-swarm")
    status = tmp_path / "STATUS.tsv"
    status.write_text("00:00Z\tfw\tstatus\tok\tcommits=1\n")
    assert P.landed_proof(repo, "lane/status-swarm", "main", status) == (True, "status-commits")


def test_status_head_must_be_on_main_or_copied(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "lane/head-swarm")
    (repo / "h").write_text("h\n"); git(repo, "add", "h"); git(repo, "commit", "-qm", "job head")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    (repo / "m").write_text("m\n"); git(repo, "add", "m"); git(repo, "commit", "-qm", "main move")
    moved = git(repo, "rev-parse", "HEAD")
    status = tmp_path / "STATUS.tsv"
    # a branch tip that is a plain main commit: created at base, moved to moved; its job head is only on the lane
    git(repo, "branch", "-f", "lane/head-swarm", moved)
    status.write_text(f"00:00Z\tfw\thead\tok\tcommits=1 sha={head[:10]}\n")
    assert P.landed_proof(repo, "lane/head-swarm", "main", status) == (False, "job-head-not-on-main")
    status.write_text("00:00Z\tfw\thead\tok\tcommits=1\n")   # no head named in the row
    assert P.landed_proof(repo, "lane/head-swarm", "main", status) == (True, "status-commits")
    status.write_text("00:00Z\tfw\thead\tok\tcommits=1 sha=deadbeef\n")   # head unknown to git
    assert P.landed_proof(repo, "lane/head-swarm", "main", status) == (True, "status-commits")
    git(repo, "cherry-pick", head)   # copies the head onto main under another sha
    status.write_text(f"00:00Z\tfw\thead\tok\tcommits=1 sha={head[:10]}\n")
    assert P.landed_proof(repo, "lane/head-swarm", "main", status) == (True, "status-commits")
    status.write_text(f"00:00Z\tfw\thead\tok\tcommits=1 sha={head}\n")
    assert P.landed_proof(repo, "lane/head-swarm", "main", status) == (True, "status-commits")
    # head itself on main (the fast-forward case), including a short sha
    git(repo, "checkout", "-qb", "lane/onmain-swarm", "main")
    (repo / "s").write_text("s\n"); git(repo, "add", "s"); git(repo, "commit", "-qm", "status")
    own = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--ff-only", "-q", "lane/onmain-swarm")
    status.write_text(f"00:00Z\tfw\tonmain\tok\tcommits=1 sha={own[:10]}\n")
    assert P.landed_proof(repo, "lane/onmain-swarm", "main", status) == (True, "status-commits")


def test_a_rebuilt_pr_copy_is_landed_proof(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "lane/rebuilt-swarm")
    (repo / "r").write_text("r\n"); git(repo, "add", "r"); git(repo, "commit", "-qm", "rebuilt work")
    git(repo, "checkout", "-q", "main")
    (repo / "m").write_text("m\n"); git(repo, "add", "m"); git(repo, "commit", "-qm", "main moved")
    git(repo, "cherry-pick", "lane/rebuilt-swarm")
    status = tmp_path / "STATUS.tsv"
    status.write_text("")
    assert P.landed_proof(repo, "lane/rebuilt-swarm", "main", status) == (True, "copied")


def test_claim_parsing_and_negation():
    assert P.claim("merged as abc1234") == "abc1234"
    assert P.claim("landed: ABC1234") == "abc1234"
    assert P.claim("merged abc1234") == "abc1234"
    assert P.claim("not yet merged at abc1234") == ""      # every claim negated
    assert P.claim("never landed: abc1234") == ""
    assert P.claim("no claim here") == ""


def test_revs_lane_name_and_tid_edges(tmp_path):
    repo = mkrepo(tmp_path)
    head = P._rev(repo, "main")
    assert P.revs(repo, [head[:9], "0" * 9, "main", ""]) == {head[:9]: head, "main": head}
    assert P.lane_name("refs/heads/lane/x-swarm") == "lane/x-swarm"
    assert P.lane_name("refs/archive/lane/x-swarm") == "lane/x-swarm"
    assert P._tid("lane/foo-swarm") == "foo"
    assert P._tid("lane/foo-train") == "foo"
    assert P._tid("lane/foo") == ""
    assert P._status_proves(tmp_path / "STATUS.tsv", "") is False   # no tid is never proof


def test_flat_shim_forwards_attribute_writes():
    from swarm.core.landing import proof as lp
    real = lp._run
    try:
        lp._run = lambda *a, **k: (0, "")
        assert P._run is not real   # the write reached the moved module's own global
    finally:
        lp._run = real
    assert P._run is real


def test_threads_that_ask_together_read_a_main_once(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    for name in ("one", "two"):
        git(repo, "checkout", "-qb", name, "main"); (repo / f"{name}.txt").write_text(name); git(repo, "add", "-A"); git(repo, "commit", "-qm", name)
    git(repo, "checkout", "-q", "main"); git(repo, "cherry-pick", "one"); git(repo, "commit", "--amend", "-qm", "one, rebased")
    main, reads, real = git(repo, "rev-parse", "main"), [], P._numstat_digests
    def slow(repo, *revs):
        if revs == (main,): reads.append(revs); time.sleep(0.2)
        return real(repo, *revs)
    monkeypatch.setattr(P, "_numstat_digests", slow)
    got = {}
    asks = [threading.Thread(target=lambda n=n: got.update({n: P.copied(str(repo), git(repo, "rev-parse", n), main)})) for n in ("one", "two")]
    for t in asks: t.start()
    for t in asks: t.join()
    assert got == {"one": main, "two": ""} and len(reads) == 1


def test_main_numstats_reuse_a_snapshot_of_the_same_tip_without_git(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    main = git(repo, "rev-parse", "main")
    P._read_main_numstats.cache_clear()
    cold = P._read_main_numstats(str(repo), main)
    assert cold == P._digests(P._numstats(str(repo), main))
    calls, real = [], P._numstat_digests
    def spy(repo_, *revs):
        calls.append(revs)
        return real(repo_, *revs)
    monkeypatch.setattr(P, "_numstat_digests", spy)
    P._read_main_numstats.cache_clear()
    again = P._read_main_numstats(str(repo), main)
    assert again == cold
    assert calls == []   # the tip has not moved: the saved snapshot answers without one git log


def test_main_numstats_are_cached_incrementally_and_fall_back_when_rewritten(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    first = git(repo, "rev-parse", "main")
    P._read_main_numstats.cache_clear()
    cold = P._read_main_numstats(str(repo), first)
    assert cold == P._digests(P._numstats(str(repo), first))
    (repo / "b.txt").write_text("b\nb\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "second")
    second = git(repo, "rev-parse", "main")
    calls, real = [], P._numstat_digests
    def spy(repo_, *revs):
        calls.append(revs)
        return real(repo_, *revs)
    monkeypatch.setattr(P, "_numstat_digests", spy)
    P._read_main_numstats.cache_clear()
    inc = P._read_main_numstats(str(repo), second)
    assert calls == [(f"{first}..{second}",)]
    assert inc == P._digests(P._numstats(str(repo), second))
    git(repo, "reset", "--hard", first)
    (repo / "c.txt").write_text("c\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "rewritten")
    third = git(repo, "rev-parse", "main")
    calls.clear()
    P._read_main_numstats.cache_clear()
    rewritten = P._read_main_numstats(str(repo), third)
    assert calls == [(third,)]
    assert rewritten == P._digests(P._numstats(str(repo), third))


def test_a_claimed_merge_counts_only_when_the_sha_is_on_main(tmp_path):
    repo = mkrepo(tmp_path)
    on_main = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "lane/x-swarm")
    (repo / "b").write_text("b\n"); git(repo, "add", "b"); git(repo, "commit", "-qm", "b")
    off_main = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    assert P.claim_landed(str(repo), "main", f"merged lane/x-swarm as {on_main[:12]} on main") == ("landed", on_main)
    assert P.claim_landed(str(repo), "main", f"merged lane/x-swarm as {off_main[:12]} on main")[0] == "unverified"
    assert P.claim_landed(str(repo), "main", "landed: deadbee1234")[0] == "unverified"   # a sha this host never got


def test_a_reverted_landing_is_not_done_until_it_is_put_back(tmp_path):
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "lane/aa-swarm")
    (repo / "aa.py").write_text("aa"); git(repo, "add", "aa.py"); git(repo, "commit", "-qm", "aa")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--no-ff", "-q", "-m", "Merge aa\n\nTested: pytest pass", "lane/aa-swarm")
    git(repo, "branch", "-qD", "lane/aa-swarm")
    gaps = lambda: P.done_gaps(P.done_facts(repo, "main", tmp_path), ["aa"], tip)
    assert gaps() == []
    git(repo, "revert", "--no-edit", "-m", "1", "HEAD")
    assert gaps() == ["merge"]
    git(repo, "revert", "--no-edit", "HEAD")
    assert gaps() == []


def test_landed_verify_removes_false_rows_and_requeues_only_on_apply(tmp_path):
    from swarm.core.landing import archive
    repo, root = mkrepo(tmp_path), tmp_path / "swarm"
    for d in ("queue", "taken", "done"):
        (root / d).mkdir(parents=True)
    git(repo, "checkout", "-qb", "lane/proven-swarm")
    (repo / "p").write_text("p"); git(repo, "add", "p"); git(repo, "commit", "-qm", "proven")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge proven", "lane/proven-swarm")
    git(repo, "branch", "lane/empty-swarm", "main~1")
    git(repo, "checkout", "-qb", "lane/ahead-swarm", "main~1")
    (repo / "x").write_text("x"); git(repo, "add", "x"); git(repo, "commit", "-qm", "ahead")
    git(repo, "checkout", "-q", "main")
    listed = "lane/proven-swarm\nlane/empty-swarm\nlane/ahead-swarm\n"
    (root / "landed.txt").write_text(listed)
    for tid in ("empty", "ahead"):
        (root / "done" / f"{tid}.md").write_text(f"cwd: {repo}\nlane: any\nfix {tid}\n")
    (root / "STATUS.tsv").write_text("00:00Z\tfw\tahead\tok\tcommits=1\n")

    archive.scan(root, root / "telemetry.db", apply=False, repos=[repo])
    assert (root / "landed.txt").read_text() == listed and not list((root / "queue").iterdir())
    archive.scan(root, root / "telemetry.db", apply=True, repos=[repo])
    assert (root / "landed.txt").read_text().split() == ["lane/proven-swarm"]
    assert sorted(p.name for p in (root / "queue").iterdir()) == ["ahead-cont.md", "empty-cont.md"]


def test_readonly_git_repeats_inside_one_pass_reuse_the_first_answer(tmp_path, monkeypatch):
    """One landing pass runs an identical read-only git call once: the second lookup of the same repo and args adds no git run."""
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "lane/x-swarm", "main")
    (repo / "x.txt").write_text("x"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "x")
    git(repo, "checkout", "-q", "main")
    runs = []
    real = subprocess.run
    def spy(cmd, **kw):
        if cmd[:3] == ["git", "-C", str(repo)] and cmd[3:5] == ["reflog", "show"]:
            runs.append(tuple(cmd))
        return real(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    from swarm.core.landing import state as LS
    from swarm.core.landing.proof import ref_pass
    with ref_pass():
        LS.git_output(repo, "reflog", "show", "--format=%H", "refs/heads/lane/x-swarm")
        LS.git_output(repo, "reflog", "show", "--format=%H", "refs/heads/lane/x-swarm")
    assert len(runs) == 1


def test_creation_base_reads_the_reflog_file_without_a_git_process(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "lane/x-swarm")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    tip = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "lane/empty-swarm", "HEAD")
    assert P._creation_base(str(repo), "refs/heads/lane/x-swarm") == base
    assert P._creation_base(str(repo), "refs/heads/lane/empty-swarm") == tip
    runs = []
    real = subprocess.run
    def spy(cmd, **kw):
        if "reflog" in [str(x) for x in cmd]: runs.append(tuple(cmd))
        return real(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    assert P._creation_base(str(repo), "refs/heads/lane/x-swarm") == base
    assert P._creation_base(str(repo), "refs/heads/lane/empty-swarm") == tip
    assert runs == []


def test_gq_reads_are_memoized_inside_a_pass(tmp_path, monkeypatch):
    from swarm.ops_loop import gq
    repo = mkrepo(tmp_path)
    runs = []
    real = subprocess.run
    def spy(cmd, **kw):
        if "--no-optional-locks" in [str(x) for x in cmd]: runs.append(tuple(cmd))
        return real(cmd, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    expected = git(repo, "rev-parse", "main") + "\n"
    with P.ref_pass():
        assert gq(repo, "rev-parse", "--verify", "-q", "main") == expected
        assert gq(repo, "rev-parse", "--verify", "-q", "main") == expected
    assert len(runs) == 1


def test_archived_lane_lookup_does_not_scan_every_ref_per_lane(tmp_path, monkeypatch):
    """A pass resolving many archived lanes must not fnmatch every archive ref for each lane (quadratic tidy CPU)."""
    repo = mkrepo(tmp_path)
    sha = git(repo, "rev-parse", "HEAD")
    n = 60
    for i in range(n):
        git(repo, "update-ref", f"refs/archive/lane/a{i}-swarm", sha)
    calls = []
    real = P.fnmatch.fnmatchcase
    def spy(name, pat):
        calls.append((name, pat)); return real(name, pat)
    monkeypatch.setattr(P.fnmatch, "fnmatchcase", spy)
    with P.ref_pass():
        got = [P.lane_ref(repo, f"lane/a{i}-swarm") for i in range(n)]
    assert got == [f"refs/archive/lane/a{i}-swarm" for i in range(n)]
    assert len(calls) <= n, f"{len(calls)} fnmatch calls for {n} lanes"


def test_holds_reuses_immutable_pair_facts_and_a_new_tip_reproves(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    old = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "lane/holds-swarm")
    (repo / "h").write_text("h\n"); git(repo, "add", "h"); git(repo, "commit", "-qm", "h")
    tip = git(repo, "rev-parse", "HEAD")
    assert P.holds(str(repo), tip, old, "main") is True
    P._holds.cache_clear()
    calls, real = [], P._run
    def spy(repo_, *a):
        if a[:2] == ("merge-base", "--is-ancestor"): calls.append(a)
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    assert P.holds(str(repo), tip, old, "main") is True
    assert calls == [], "the unchanged commit pair must come back from the cache"
    (repo / "h2").write_text("h2\n"); git(repo, "add", "h2"); git(repo, "commit", "-qm", "h2")
    moved = git(repo, "rev-parse", "HEAD")
    assert P.holds(str(repo), moved, old, "main") is True
    assert calls == [("merge-base", "--is-ancestor", old, moved)], "a moved branch head is a new cache key"
