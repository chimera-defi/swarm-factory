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


def test_a_ref_pass_shares_one_refs_read_between_worktrees(tmp_path, monkeypatch):
    """A checkout and its worktree answer refs from the same object store: one for-each-ref serves both in a pass."""
    repo = mkrepo(tmp_path)
    git(repo, "branch", "lane/x-swarm", "main")
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "lane/x-swarm")
    calls, key_calls, real = [], [], P._run
    def spy(repo_, *a):
        if a and a[0] == "for-each-ref": calls.append((str(repo_), a))
        if a[:2] == ("rev-parse", "--path-format=absolute"): key_calls.append(str(repo_))
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    with P.ref_pass():
        assert P.lane_ref(repo, "lane/x-swarm") == "refs/heads/lane/x-swarm"
        assert P.lane_ref(wt, "lane/x-swarm") == "refs/heads/lane/x-swarm"
        assert P.lane_tips(wt)["lane/x-swarm"][0] == "refs/heads/lane/x-swarm"
    assert len(calls) == 1, f"refs read {len(calls)} times for one object store"
    assert str(wt) not in key_calls, "a worktree root should resolve its common git dir from .git/commondir without a git process"


def test_ref_pass_scans_landing_namespaces_and_keeps_other_ref_meaning(tmp_path, monkeypatch):
    """The pass need not enumerate refs/pull noise, but a tag or an explicit ref outside the landing namespaces still resolves."""
    repo = mkrepo(tmp_path)
    sha = git(repo, "rev-parse", "main")
    git(repo, "tag", "v1", "main")
    git(repo, "update-ref", "refs/pull/1/head", sha)
    calls, real = [], P._run
    def spy(repo_, *a):
        if a and a[0] == "for-each-ref": calls.append(a)
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    with P.ref_pass():
        assert P._rev(repo, "main") == sha
        assert P._rev(repo, "v1") == sha
        view = P._PASS_REFS.get()
        assert "refs/pull/1/head" not in view._refs[P.repo_key(repo)]
        assert P._rev(repo, "refs/pull/1/head") == sha
    scans = [a for a in calls if "--sort=committerdate" in a]
    assert len(scans) == 1
    assert all(p in scans[0] for p in P.REF_SCAN_PATTERNS)
    assert "refs/pull/" not in scans[0]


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

# merged from test_915_handland.py
"""A proof landing (hand merge or owner PR merge) records source branch, source commit and
landed commit in the same step: one credit_lands call lands the task with all three."""
import datetime as dt
import pathlib as _915handland_pathlib
import sqlite3

from conftest import git as _915handland_git, mkrepo as _915handland_mkrepo


def _credit(repo, brief="foo", job="foo", head=True):
    import tempfile
    from swarm.core import telemetry, task as core
    tmp = _915handland_pathlib.Path(tempfile.mkdtemp())
    root = tmp / "root"; (root / "done").mkdir(parents=True)
    (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nlane: any\nfix\n")
    db = root / "telemetry.db"; con = telemetry.connect(path=db)
    tip = _915handland_git(repo, "rev-parse", f"lane/{job}-swarm").strip()
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j1',?,?,1,?,?,'2026-12-25T10:00Z')",
                (job, brief, tip if head else "", tip)); con.commit()
    core.open_task(db, brief, project="p", branch=f"lane/{job}-swarm"); core.set_step(db, brief, "built")
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    added = telemetry.credit_lands(con, root=root, now=now, briefs=[brief], cwds={job: str(repo)})
    con.commit()
    lands = con.execute("SELECT branch, merge_sha FROM lands WHERE brief_id=?", (brief,)).fetchall()
    row = core.get_task(db, brief)
    con.close()
    return added, lands, row


def test_a_hand_squash_merge_records_all_three_in_the_same_step(tmp_path):
    repo = _915handland_mkrepo(tmp_path / "repo")
    _915handland_git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); _915handland_git(repo, "add", "f.txt"); _915handland_git(repo, "commit", "-qm", "work")
    tip = _915handland_git(repo, "rev-parse", "lane/foo-swarm").strip()
    _915handland_git(repo, "checkout", "-q", "main")
    _915handland_git(repo, "merge", "-q", "--squash", "lane/foo-swarm"); _915handland_git(repo, "commit", "-qm", "hand squash merge")
    squash = _915handland_git(repo, "rev-parse", "main").strip()

    added, lands, row = _credit(repo)
    assert added == 1, lands
    assert lands == [("lane/foo-swarm", squash)], lands
    assert (row["state"], row["step"]) == ("landed", "merged"), row
    assert row["branch"] == "lane/foo-swarm", row
    assert row["source_sha"] == tip, row
    assert row["landed_sha"] == squash, row


def test_a_train_row_merge_beats_the_tip_fallback_in_the_same_step(tmp_path):
    repo = _915handland_mkrepo(tmp_path / "repo")
    _915handland_git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); _915handland_git(repo, "add", "f.txt"); _915handland_git(repo, "commit", "-qm", "work")
    tip = _915handland_git(repo, "rev-parse", "lane/foo-swarm").strip()
    _915handland_git(repo, "checkout", "-q", "main")
    _915handland_git(repo, "merge", "-q", "--ff-only", "lane/foo-swarm")
    (repo / "m.txt").write_text("m\n"); _915handland_git(repo, "add", "m.txt"); _915handland_git(repo, "commit", "-qm", "train merge")
    merged = _915handland_git(repo, "rev-parse", "main").strip()

    import json as _json
    import tempfile
    from swarm.core import telemetry, task as core
    tmp = _915handland_pathlib.Path(tempfile.mkdtemp())
    root = tmp / "root"; (root / "done").mkdir(parents=True)
    (root / "done" / "foo.md").write_text(f"cwd: {repo}\nlane: any\nfix\n")
    gd = _915handland_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    _json.dump({"branches": {"lane/foo-swarm": {"state": "merged", "note": "resolver output lane/res landed ok", "src": tip},
                             "lane/res": {"note": "merged by train", "sha": merged, "repo": gd}}}, open(root / "train.json", "w"))
    db = root / "telemetry.db"; con = telemetry.connect(path=db)
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES ('j1','foo','foo',1,?,?,'2026-12-25T10:00Z')", (tip, "")); con.commit()
    core.open_task(db, "foo", project="p", branch="lane/foo-swarm"); core.set_step(db, "foo", "built")
    now = dt.datetime(2099, 12, 26, 2, 0, tzinfo=dt.timezone.utc)
    added = telemetry.credit_lands(con, root=root, now=now, briefs=["foo"], cwds={"foo": str(repo)})
    con.commit()
    lands = con.execute("SELECT merge_sha FROM lands WHERE brief_id='foo'").fetchall()
    row = core.get_task(db, "foo")
    con.close()
    assert added == 1, lands
    assert lands == [(merged,)], lands
    assert row["landed_sha"] == merged, row   # the train row's merge, not the lane tip fallback
    assert row["source_sha"] == tip, row


def test_an_owner_pr_merge_commit_records_all_three_in_the_same_step(tmp_path):
    repo = _915handland_mkrepo(tmp_path / "repo")
    _915handland_git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    (repo / "f.txt").write_text("x\n"); _915handland_git(repo, "add", "f.txt"); _915handland_git(repo, "commit", "-qm", "work")
    tip = _915handland_git(repo, "rev-parse", "lane/foo-swarm").strip()
    _915handland_git(repo, "checkout", "-q", "main")
    _915handland_git(repo, "merge", "-q", "--no-ff", "-m", "Merge PR lane/foo-swarm", "lane/foo-swarm")
    mergec = _915handland_git(repo, "rev-list", "-1", "--merges", "main").strip()

    added, lands, row = _credit(repo)
    assert added == 1, lands
    assert lands == [("lane/foo-swarm", mergec)], lands
    assert (row["state"], row["step"]) == ("landed", "merged"), row
    assert row["branch"] == "lane/foo-swarm", row
    assert row["source_sha"] == tip, row
    assert row["landed_sha"] == mergec, row

# merged from test_landed_outcome_998.py
"""a proof landing whose job changed nothing, or whose commit already landed under another brief, is recorded
as 'no change' or 'duplicate' (lands.outcome) and no longer counts as landed (jobs.landed)."""
import datetime as _landedoutcome998_dt
import pathlib as _landedoutcome998_pathlib
import tempfile

from conftest import git as _landedoutcome998_git, mkrepo as _landedoutcome998_mkrepo

NOW = _landedoutcome998_dt.datetime(2099, 12, 27, 2, 0, tzinfo=_landedoutcome998_dt.timezone.utc)


def _root(repo):
    root = _landedoutcome998_pathlib.Path(tempfile.mkdtemp()) / "root"; (root / "done").mkdir(parents=True)
    return root


def _job(con, job, brief, head, base, ended="2099-12-26T01:00Z"):
    con.execute("INSERT INTO jobs (id, job, brief_id, success, head_sha, base_sha, ended) VALUES (?,?,?,1,?,?,?)", (job, job, brief, head, base, ended))


def test_a_job_that_changed_nothing_is_no_change_not_landed(tmp_path):
    from swarm.core import telemetry
    repo = _landedoutcome998_mkrepo(tmp_path / "repo")
    _landedoutcome998_git(repo, "checkout", "-q", "-b", "lane/foo-swarm", "main")
    base = _landedoutcome998_git(repo, "rev-parse", "main").strip()
    _landedoutcome998_git(repo, "checkout", "-q", "main")
    (repo / "m.txt").write_text("m\n"); _landedoutcome998_git(repo, "add", "m.txt"); _landedoutcome998_git(repo, "commit", "-qm", "main moves on")
    _landedoutcome998_git(repo, "checkout", "-q", "lane/foo-swarm"); _landedoutcome998_git(repo, "merge", "-q", "--ff-only", "main")   # the branch picks up the moved main and no commit of its own
    _landedoutcome998_git(repo, "checkout", "-q", "main")
    db = tmp_path / "telemetry.db"; con = telemetry.connect(path=db)
    _job(con, "foo", "foo", base, base); con.commit()
    assert telemetry.credit_lands(con, root=_root(repo), now=NOW, briefs=["foo"], cwds={"foo": str(repo)}) == 1
    con.commit()
    assert con.execute("SELECT landed FROM jobs WHERE id='foo'").fetchone() == (0,)
    assert con.execute("SELECT outcome FROM lands WHERE brief_id='foo'").fetchone() == ("no change",)
    con.close()


def test_a_commit_that_already_landed_under_another_brief_is_a_duplicate(tmp_path):
    from swarm.core import telemetry
    con = telemetry.connect(path=tmp_path / "telemetry.db")
    _job(con, "foo", "foo", "abc", "base0"); _job(con, "bar", "bar", "abc", "base0", "2099-12-26T02:00Z")
    con.execute("INSERT INTO lands (brief_id, repo, branch, merge_sha, job_row_id, basis, ts, proof_ts) VALUES ('foo','/r','lane/foo-swarm','abc','foo','proof','2099-12-26T01:00Z','2099-12-26T01:00Z')")
    con.commit()
    assert telemetry._outcome(con, "bar", ("bar", "bar", 1, "abc", "base0"), set()) == "duplicate"
    assert telemetry._outcome(con, "baz", ("baz", "baz", 1, "def", "base0"), set()) is None
    assert telemetry._outcome(con, "qux", ("qux", "qux", 1, "base0", "base0"), set()) == "no change"
    con.close()

# merged from test_repaired_brief_1109.py
"""lands.repaired_brief counts a real repair of that landing, not normal follow-up work.

Within 7 days of a landing, a later landed row is a repair only when it is a fix of the same brief
(its id or -cont/-retry/-rq/-again/-r chain), names the earlier merge sha in its brief id, branch or
job names, or the earlier landing was reverted and the later row is on the same ask or names the
earlier brief. A same-ask follow-up with none of those stays repaired=NULL (asked_again_ts still fills).
On the old code the same-ask follow-ups (bf-502-*, bf-507-*) were filled as repaired.
"""
import sqlite3 as _repairedbrief1109_sqlite3
import subprocess as _repairedbrief1109_subprocess

from swarm.core import telemetry_ingest as ingest


def _git(cwd, *args):
    return _repairedbrief1109_subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repairedbrief1109_job(con, rid, brief, ask, started, ended):
    con.execute("INSERT INTO jobs (id, job, brief_id, ask_id, started, queued, ended) VALUES (?,?,?,?,?,?,?)",
                (rid, brief, brief, str(ask), started, started, ended))


def test_repaired_brief_counts_real_repairs_not_same_ask_followups(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@localhost")
    _git(repo, "config", "user.name", "t")
    (repo / "f.txt").write_text("base\n")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "lane/bf-501-base-swarm")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "a")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "lane/bf-501-base-swarm", "-m", "merge a")
    merge_a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "revert", "-m", "1", "--no-edit", "HEAD")
    revert_a = _git(repo, "rev-parse", "HEAD")
    gdir = str(repo / ".git")

    sha_b, sha_c, sha_d, sha_e, sha_one, sha_seven, sha_f = ("b" * 40, "c" * 40, "d" * 40, "e" * 40,
                                                              "1" * 40, "7" * 40, "f" * 40)
    sha_repair = "bf-505-repair-" + sha_e
    # (brief, ask, merge_sha, land ts, job started, job ended)
    rows = [
        ("bf-501-base", 501, merge_a, "2026-12-20T10:30Z", "2026-12-20T10:00Z", "2026-12-20T10:30Z"),
        ("bf-501-nextstep", 501, sha_f, "2026-12-20T11:30Z", "2026-12-20T11:00Z", "2026-12-20T11:30Z"),
        ("bf-502-follow", 502, sha_b, "2026-12-20T12:00Z", "2026-12-20T11:30Z", "2026-12-20T12:00Z"),
        ("bf-502-part2", 502, sha_c, "2026-12-20T14:00Z", "2026-12-20T13:30Z", "2026-12-20T14:00Z"),
        ("bf-503-target", 503, sha_d, "2026-12-20T15:00Z", "2026-12-20T14:30Z", "2026-12-20T15:00Z"),
        ("bf-503-target-fix", 503, sha_f, "2026-12-20T16:00Z", "2026-12-20T15:30Z", "2026-12-20T16:00Z"),
        ("bf-504-sha", 504, sha_e, "2026-12-20T17:00Z", "2026-12-20T16:30Z", "2026-12-20T17:00Z"),
        (sha_repair, 505, sha_f, "2026-12-20T18:00Z", "2026-12-20T17:30Z", "2026-12-20T18:00Z"),
        ("bf-506-chain", 506, sha_one, "2026-12-20T19:00Z", "2026-12-20T18:30Z", "2026-12-20T19:00Z"),
        ("bf-506-chain-again", 506, sha_f, "2026-12-21T19:00Z", "2026-12-21T18:30Z", "2026-12-21T19:00Z"),
        ("bf-507-alpha", 507, sha_seven, "2026-12-22T10:00Z", "2026-12-22T09:30Z", "2026-12-22T10:00Z"),
        ("bf-507-beta", 507, sha_f, "2026-12-22T12:00Z", "2026-12-22T11:30Z", "2026-12-22T12:00Z"),
    ]
    con = _repairedbrief1109_sqlite3.connect(tmp_path / "t.db")
    try:
        con.execute("CREATE TABLE lands (brief_id TEXT PRIMARY KEY, repo TEXT, branch TEXT, merge_sha TEXT, job_row_id TEXT, ts TEXT, outcome TEXT, reverted_sha TEXT, repaired_brief TEXT, repaired_ts TEXT, asked_again_ts TEXT)")
        con.execute("CREATE TABLE jobs (id TEXT, job TEXT, brief_id TEXT, ask_id TEXT, started TEXT, queued TEXT, ended TEXT)")
        for n, (brief, ask, sha, ts, started, ended) in enumerate(rows):
            rid = f"r{n}"
            _repairedbrief1109_job(con, rid, brief, ask, started, ended)
            con.execute("INSERT INTO lands VALUES (?,?,?,?,?, ?,NULL,NULL,NULL,NULL,NULL)",
                        (brief, gdir, f"lane/{brief}-swarm", sha, rid, ts))
        con.commit()
        ingest.fill_after_lands(con, root=tmp_path)
        got = {r[0]: r[1:] for r in con.execute(
            "SELECT brief_id, reverted_sha, repaired_brief, repaired_ts, asked_again_ts FROM lands").fetchall()}
    finally:
        con.close()
    # reverted + same-ask later landing repairs bf-501; -fix and -again chain repair bf-503/bf-506;
    # the sha-named bf-505 row repairs bf-504. Same-ask follow-ups bf-502/bf-507 are not repairs.
    assert got["bf-501-base"] == (revert_a, "bf-501-nextstep", "2026-12-20T11:30Z", "2026-12-20T11:00Z")
    assert got["bf-502-follow"] == (None, None, None, "2026-12-20T13:30Z")
    assert got["bf-503-target"] == (None, "bf-503-target-fix", "2026-12-20T16:00Z", "2026-12-20T15:30Z")
    assert got["bf-504-sha"] == (None, sha_repair, "2026-12-20T18:00Z", None)
    assert got["bf-506-chain"] == (None, "bf-506-chain-again", "2026-12-21T19:00Z", "2026-12-21T18:30Z")
    assert got["bf-507-alpha"] == (None, None, None, "2026-12-22T11:30Z")
    for brief in ("bf-501-nextstep", "bf-502-part2", "bf-503-target-fix", sha_repair, "bf-506-chain-again", "bf-507-beta"):
        assert got[brief] == (None, None, None, None), brief


def test_a_ref_pass_write_updates_the_view_without_relisting(tmp_path, monkeypatch):
    """A pass write (branch delete, commit moving HEAD) updates the cached refs; no second for-each-ref, no slow sorted scan."""
    from swarm.core.landing import state as LS
    repo = mkrepo(tmp_path)
    sha = git(repo, "rev-parse", "main").strip()
    git(repo, "branch", "lane/x-swarm", "main")
    calls, real = [], P._run
    def spy(repo_, *a):
        if a and a[0] == "for-each-ref": calls.append(a)
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    with P.ref_pass():
        assert P._rev(repo, "lane/x-swarm") == sha
        assert P.archived(repo) == {}
        assert LS.run_git(repo, "branch", "-D", "lane/x-swarm").returncode == 0
        assert P._rev(repo, "lane/x-swarm") == ""
        (repo / "b.txt").write_text("b\n")
        assert LS.run_git(repo, "add", "b.txt").returncode == 0
        assert LS.run_git(repo, "commit", "-qm", "b").returncode == 0
        new = git(repo, "rev-parse", "main").strip()
        assert P._rev(repo, "main") == new
    assert len(calls) == 1, f"refs listed {len(calls)} times inside one pass"


def test_pass_ref_view_reaches_fan_worker_threads(tmp_path, monkeypatch):
    """A worker thread of the pass reuses the pass ref view instead of re-listing refs on its own."""
    from swarm.core.config import _PASS_GIT_ID, _PASS_GIT_TTL
    from swarm.core.landing import train
    repo = mkrepo(tmp_path)
    sha = git(repo, "rev-parse", "main").strip()
    git(repo, "branch", "lane/x-swarm", "main")
    calls, real = [], P._run
    def spy(repo_, *a):
        if a and a[0] == "for-each-ref": calls.append(a)
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    monkeypatch.setitem(train._FAN_GIT, "pid", None)
    with P.ref_pass():
        train._FAN_GIT.update(pid=_PASS_GIT_ID.get(), ttl=_PASS_GIT_TTL.get(), view=P.pass_view())
        got = []
        t = threading.Thread(target=lambda: (train._fan_thread(), got.append(P._rev(repo, "lane/x-swarm"))))
        t.start(); t.join()
        assert got == [sha]
        assert P._rev(repo, "lane/x-swarm") == sha
    assert len(calls) == 1, f"refs listed {len(calls)} times across threads"


def test_ancestor_memo_asks_git_once_per_pair(tmp_path, monkeypatch):
    """merge-base --is-ancestor over immutable shas is memoized per process: repeats spawn no second git call."""
    repo = mkrepo(tmp_path)
    base = git(repo, "rev-parse", "main").strip()
    (repo / "b.txt").write_text("b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "b")
    tip = git(repo, "rev-parse", "main").strip()
    calls, real = [], P._run
    def spy(repo_, *a):
        if a and a[0] == "merge-base": calls.append(a)
        return real(repo_, *a)
    monkeypatch.setattr(P, "_run", spy)
    P._ANCESTOR.clear()
    try:
        assert P._ancestor(repo, base, tip) == 0
        assert P._ancestor(repo, base, tip) == 0
        assert P._ancestor(repo, tip, base) == 1
        assert P._ancestor(repo, tip, base) == 1
        assert len(calls) == 2, f"merge-base called {len(calls)} times for two pairs"
    finally:
        P._ANCESTOR.clear()


def test_ancestor_memo_reasks_after_a_replace_ref(tmp_path, monkeypatch):
    """A `git replace` rewrites the ancestry of existing shas: the memo must not answer from before it."""
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "side")
    (repo / "s").write_text("s\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "side")
    git(repo, "checkout", "-q", "main")
    (repo / "m").write_text("m\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "main")
    old, tip = git(repo, "rev-parse", "side").strip(), git(repo, "rev-parse", "main").strip()
    P._ANCESTOR.clear()
    try:
        assert P._ancestor(str(repo), old, tip) == 1          # side is not on main's history
        assert P._ancestor(str(repo), old, tip) == 1          # the memo answers the repeat
        git(repo, "replace", "--graft", tip, old)
        assert P._ancestor(str(repo), old, tip) == 0          # the replace ref rewrote it: re-asked, not the stale memo
        git(repo, "replace", "-d", tip)
        assert P._ancestor(str(repo), old, tip) == 1          # and back again
    finally:
        P._ANCESTOR.clear()


def test_replace_ref_invalidates_commit_and_holds_caches_directly(tmp_path, monkeypatch):
    """Replace-ref freshness is checked on every sha-keyed proof cache, not only after an _ancestor call."""
    monkeypatch.setattr(P, "ROOT", tmp_path / "state")
    repo = mkrepo(tmp_path)
    git(repo, "checkout", "-qb", "side")
    (repo / "s").write_text("s\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "side")
    git(repo, "checkout", "-q", "main")
    (repo / "m").write_text("m\n"); git(repo, "add", "-A"); git(repo, "commit", "-qm", "main")
    old, tip = git(repo, "rev-parse", "side").strip(), git(repo, "rev-parse", "main").strip()
    assert old not in P._commits_on(str(repo), tip)
    assert P.holds(str(repo), tip, old, tip) is False
    git(repo, "replace", "--graft", tip, old)
    assert old in P._commits_on(str(repo), tip)
    assert P.holds(str(repo), tip, old, tip) is True
    git(repo, "replace", "-d", tip)
    assert old not in P._commits_on(str(repo), tip)
    assert P.holds(str(repo), tip, old, tip) is False
