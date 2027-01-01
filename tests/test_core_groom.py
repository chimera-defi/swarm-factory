"""Groom: folding queued briefs never loses one and never changes who or where it runs."""
import os
import time

from conftest import git, mkrepo, point_root


def _setup(swarm_stack, tmp_path, monkeypatch):
    from conftest import lane
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")   # the publish runs `swarm add` on the temp root
    st = swarm_stack({"plain": lane()})
    from swarm import ops_loop  # noqa: F401 (wires the groom)
    from swarm.core import groom
    from swarm.core.landing import batch
    (st.root / "queue-merged").mkdir()
    return groom, batch, st.root, mkrepo(tmp_path / "repo")


def _brief(root, tid, cwd, body=None, lane="any", by="alice"):
    body = body or f"Fix {tid}; REPORT: result."
    p = root / "queue" / f"{tid}.md"
    p.write_text(f"cwd: {cwd}\nlane: {lane}\nby: {by}\n{body}\n")
    os.utime(p, (time.time() - 120,) * 2)
    return p


def _queued(root):
    return sorted(p.stem for p in (root / "queue").glob("*.md"))


def test_small_briefs_fold_only_when_owner_cwd_lane_and_branch_allow(swarm_stack, tmp_path, monkeypatch):
    groom, _, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    other = tmp_path / "wt2"
    git(repo, "worktree", "add", "-q", "--detach", str(other), "main")
    git(repo, "branch", "lane/sw-held-swarm", "main")   # earlier work under this id
    git(repo, "checkout", "-q", "lane/sw-held-swarm")
    (repo / "e").write_text("e")
    git(repo, "add", "e")
    git(repo, "commit", "-qm", "earlier")
    git(repo, "checkout", "-q", "main")
    for tid in ("sw-a", "sw-b", "sw-held"):
        _brief(root, tid, repo)
    _brief(root, "sw-pinned", repo, lane="plain")
    _brief(root, "sw-bob", repo, by="bob")
    _brief(root, "sw-there", other)
    groom.groom(root, False, {})
    got = _queued(root)
    carrier = [t for t in got if t.startswith("merged-sw-")]
    assert got == sorted(carrier + ["sw-bob", "sw-held", "sw-pinned", "sw-there"]) and len(carrier) == 1
    text = (root / "queue" / f"{carrier[0]}.md").read_text()
    assert ". sw-a" in text and ". sw-b" in text


def test_a_failed_fold_puts_the_briefs_back(swarm_stack, tmp_path, monkeypatch):
    groom, batch, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    _brief(root, "sw-a", repo)
    _brief(root, "sw-b", repo)

    def boom(*a):
        raise RuntimeError("disk full")

    monkeypatch.setattr(batch, "_add", boom)
    groom.groom(root, False, {})
    assert _queued(root) == ["sw-a", "sw-b"]


def test_resolve_briefs_are_dropped_only_with_landing_proof_and_unmerge_restores(swarm_stack, tmp_path, monkeypatch):
    groom, _, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    for n in ("a1", "a2", "a3", "m"):
        git(repo, "checkout", "-qb", f"lane/{n}-swarm", "main")
        (repo / f"{n}.txt").write_text(n)
        git(repo, "add", f"{n}.txt")
        git(repo, "commit", "-qm", n)
        git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "land m", "lane/m-swarm")
    for n in ("a1", "a2", "a3", "m", "gone"):
        _brief(root, f"rb-repo-{n}", repo, f"resolve conflicts of lane/{n}-swarm onto main, keep both intents, run the repo's tests\n"
                                          f"On your worktree rebase lane/{n}-swarm onto main.")
    flags = []
    groom.groom(root, False, {}, flag=flags.append)
    batch = [t for t in _queued(root) if t.startswith("rbb-")]
    assert _queued(root) == batch and len(batch) == 1
    assert [p.stem for p in (root / "done").glob("*.md")] == ["rb-repo-m"], "a vanished branch is not proof"
    assert any("lane/gone-swarm" in f for f in flags)
    bid = batch[0]
    (root / "queue" / f"{bid}.md").rename(root / "taken" / f"{bid}.md")
    assert groom.unmerge(root, bid).startswith("refused")
    (root / "taken" / f"{bid}.md").rename(root / "queue" / f"{bid}.md")
    assert groom.unmerge(root, bid).startswith("unmerged")
    assert _queued(root) == [f"rb-repo-{n}" for n in ("a1", "a2", "a3", "gone")]


def test_dead_dupes_and_parked_briefs_are_moved_not_deleted_and_restorable(swarm_stack, tmp_path, monkeypatch):
    groom, _, root, repo = _setup(swarm_stack, tmp_path, monkeypatch)
    git(repo, "checkout", "-qb", "lane/hunt-dead-20251225-swarm", "main")
    (repo / "d").write_text("d")
    git(repo, "add", "d")
    git(repo, "commit", "-qm", "dead")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "land dead", "lane/hunt-dead-20251225-swarm")
    _brief(root, "hunt-dead-20251225", repo, "dead sweep")
    _brief(root, "hunt-dup-a-20251225", repo, "same sweep; REPORT: result.")
    _brief(root, "hunt-dup-b-20251225", repo, "same sweep; REPORT: result.")
    parked = _brief(root, "hunt-park-20251225-cont-cont-cont", repo, "park me")
    os.utime(parked, (time.time() - 100 * 3600,) * 2)
    groom.groom(root, False, {"auto": ["park"]})
    got = _queued(root)
    assert "hunt-dead-20251225" not in got and (root / "done" / "hunt-dead-20251225.md").exists()
    dups = [t for t in got if t.startswith("hunt-dup-")]
    assert dups == ["hunt-dup-a-20251225"]
    assert (root / "queue-merged" / "hunt-dup-b-20251225.md").exists()
    assert "hunt-dup-a-20251225\thunt-dup-b-20251225" in (root / "queue-merged" / "DUPS.tsv").read_text()
    assert (root / "queue-parked" / parked.name).exists()
    assert parked.stem in (root / "queue-parked" / "REASONS.tsv").read_text()
    assert not (root / "queue" / parked.name).exists()


def test_ready_priority_preserves_task_example(tmp_path):
    from swarm.core import groom, claim, brief
    job = groom._Groom(tmp_path, False, {}, time.time(), None, None, claim)
    (tmp_path / "LAND_READY.tsv").write_text("repo\ta\tb\tc\td\tREADY\n")
    body = "Check this example:\npriority: 2"
    p = _brief(tmp_path, "rbb-repo", tmp_path / "repo", body)
    job.pri()
    headers, remaining = brief.parse_headers(p.read_text())
    assert remaining.strip() == body
    assert headers.get("priority", headers.get("pri")) == "7"

# merged from test_bf_1095_filebatch.py
"""Batch queued work by file: groom file/rv merges, prompt names branches."""
import os as _bf1095filebatch_os, re, time as _bf1095filebatch_time

from conftest import git as _bf1095filebatch_git, healthy_host, lane, mkrepo as _bf1095filebatch_mkrepo, point_root as _bf1095filebatch_point_root
from swarm.core import prompt as P


def _bf1095filebatch_setup(swarm_stack, tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")
    st = swarm_stack({"plain": lane(), "two": lane(gateway="other")}, repos={"parallel": True})
    from swarm import ops_loop  # noqa: F401 (wires the groom)
    from swarm.core import groom
    (st.root / "queue-merged").mkdir(exist_ok=True)
    return groom, st, _bf1095filebatch_mkrepo(tmp_path / "repo")


def _bf1095filebatch_brief(root, tid, cwd, body, extra="", age=120):
    p = root / "queue" / f"{tid}.md"
    p.write_text(f"cwd: {cwd}\nlane: any\nby: alice\n{extra}{body}\n")
    _bf1095filebatch_os.utime(p, (_bf1095filebatch_time.time() - age,) * 2)
    return p


def test_groom_file_merge_folds_only_overlapping_write_sets_and_keeps_special_briefs(swarm_stack, tmp_path, monkeypatch):
    groom, st, repo = _bf1095filebatch_setup(swarm_stack, tmp_path, monkeypatch); root = st.root
    _bf1095filebatch_brief(root, "hunt-a-20261228", repo, "Edit src/x.py and run the narrow test.")
    _bf1095filebatch_brief(root, "hunt-b-20261228", repo, "Change src/x.py for the fix.")
    _bf1095filebatch_brief(root, "hunt-c-20261228", repo, "Edit src/y.py alone.")
    _bf1095filebatch_brief(root, "hunt-sens-20261228", repo, "Edit src/x.py.", extra="privacy: private\n")
    _bf1095filebatch_brief(root, "bf-owner", repo, "Edit src/x.py.")
    _bf1095filebatch_brief(root, "hunt-pin-20261228", repo, "Edit src/x.py.").write_text(f"cwd: {repo}\nlane: plain\nby: alice\nEdit src/x.py.\n")
    _bf1095filebatch_brief(root, "hunt-after-20261228", repo, "Edit src/x.py.", extra="after: dep\n")
    groom.groom(root, False, {"auto": ["file"]})
    queued = sorted(p.stem for p in (root / "queue").glob("*.md"))
    carriers = [t for t in queued if t.startswith("merged-file-")]
    assert len(carriers) == 1 and not {"hunt-a-20261228", "hunt-b-20261228"} & set(queued), queued
    assert {"hunt-c-20261228", "hunt-sens-20261228", "bf-owner", "hunt-pin-20261228", "hunt-after-20261228"} <= set(queued)
    assert "hunt-a-20261228" in (root / "queue" / f"{carriers[0]}.md").read_text()
    assert (root / "queue-merged" / "hunt-a-20261228.md").exists()


def test_groom_batches_overlapping_rv_reviews_into_one_rvb_with_per_member_verdicts(swarm_stack, tmp_path, monkeypatch):
    from swarm import ops_loop
    names = [d.__name__ for d in ops_loop.duties()]
    assert names.index("groom_file") < names.index("refill") < names.index("groom")
    groom, st, repo = _bf1095filebatch_setup(swarm_stack, tmp_path, monkeypatch); root = st.root; tips = {}
    for name, path in (("a", "src/x.py"), ("b", "src/x.py"), ("c", "src/y.py")):
        _bf1095filebatch_git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main"); (repo / "src").mkdir(exist_ok=True)
        (repo / path).write_text(name + "\n"); _bf1095filebatch_git(repo, "add", path); _bf1095filebatch_git(repo, "commit", "-qm", name)
        tips[name] = _bf1095filebatch_git(repo, "rev-parse", "HEAD").strip(); _bf1095filebatch_git(repo, "checkout", "-q", "main")
    base = _bf1095filebatch_git(repo, "rev-parse", "main").strip()
    for name in ("a", "b", "c"):
        _bf1095filebatch_brief(root, f"rv-{name}-1", repo, f"First review of commits {base[:10]}..HEAD in this repo. VERDICT: land | fix | drop",
               extra=f"repo: {repo}\ncommit: {tips[name]}\npri: 7\n")
    _bf1095filebatch_brief(root, "rv2-a-1", repo, "Second review.", extra=f"repo: {repo}\ncommit: {tips['a']}\npri: 7\n")
    groom.groom(root, False, {"auto": ["file"]})
    queued = sorted(p.stem for p in (root / "queue").glob("*.md")); rvb = [t for t in queued if t.startswith("rvb-")]
    assert len(rvb) == 1 and not {"rv-a-1", "rv-b-1"} & set(queued), queued
    assert {"rv-c-1", "rv2-a-1"} <= set(queued), "non-overlap and rv2 stay queued"
    text = (root / "queue" / f"{rvb[0]}.md").read_text()
    assert re.search(r"^## \d+\. rv-a-1 \(", text, re.M) and re.search(r"^## \d+\. rv-b-1 \(", text, re.M)
    assert "VERDICT rv-a-1:" in text and "VERDICT rv-b-1:" in text


def test_report_review_writes_a_per_member_log_so_ready_verdict_sticks(swarm_stack, tmp_path, monkeypatch):
    groom, st, repo = _bf1095filebatch_setup(swarm_stack, tmp_path, monkeypatch); root = st.root; run = st.load("run"); _bf1095filebatch_point_root(root, run)
    from swarm.core.landing import ready
    ready._STATES.clear()
    (root / "out" / "rvb-repo-abc.free.log").write_text(
        "## 1. rv-a-1 (a..b)\nVERDICT rv-a-1: land\n## 2. rv-b-1 (a..c)\nVERDICT rv-b-1: fix first\nVERDICT rv-c-1: land\n")
    got = run.report_review({"id": "rvb-repo-abc", "brief": "## 1. rv-a-1 (a..b)\n## 2. rv-b-1 (a..c)\n"}, "rvb-repo-abc.free.log")
    assert got and "rv-a-1 land" in got
    assert (ready.verdict("rv", "a-1", root=root), ready.verdict("rv", "b-1", root=root), ready.verdict("rv", "c-1", root=root)) == ("land", "drop", "none")


def test_batched_land_from_a_lane_without_checkout_is_a_note_only(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"subq": lane(gateway="subq"), "two": lane(gateway="other")}); root = st.root; run = st.load("run"); _bf1095filebatch_point_root(root, run)
    from swarm.core.landing import ready
    from swarm.core import gates, reviews
    ready._STATES.clear()
    monkeypatch.setattr(ready.config, "has_checkout", lambda spec: False)
    monkeypatch.setattr(reviews, "lands_only_prose", lambda *a: False)
    monkeypatch.setattr(gates, "requeue_once", lambda *a, **k: None)
    (root / "out" / "rvb-repo-abc.subq.log").write_text("VERDICT rv-a-1: land\nVERDICT rv-b-1: drop\n")
    run.report_review({"id": "rvb-repo-abc", "brief": "## 1. rv-a-1 (a..b)\n## 2. rv-b-1 (a..c)\n", "cwd": str(tmp_path)}, "rvb-repo-abc.subq.log")
    assert (root / "out" / ("rv-a-1.subq" + ready.NOTE_ONLY)).exists()
    assert not (root / "out" / ("rv-b-1.subq" + ready.NOTE_ONLY)).exists()
    assert ready.verdict("rv", "a-1", root=root) == "none" and ready.verdict("rv", "b-1", root=root) == "drop"


def test_prompt_names_unmerged_lane_branches_changing_named_files(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"free": lane()}); repo = _bf1095filebatch_mkrepo(tmp_path / "repo"); (repo / "src").mkdir(); _bf1095filebatch_git(repo, "checkout", "-qb", "lane/fix-swarm", "main")
    (repo / "src" / "x.py").write_text("x = 1\n"); _bf1095filebatch_git(repo, "add", "src/x.py"); _bf1095filebatch_git(repo, "commit", "-qm", "fix x")
    _bf1095filebatch_git(repo, "checkout", "-q", "main"); monkeypatch.setattr(P._config, "load", lambda: {})
    out, _ = P.wrap("job-1", f"cwd: {repo}\nlane: any\npaths: src/x.py\nMake the change.\n", "build", "free", {"model": "test/model"}, cwd=str(repo))
    assert "lane/fix-swarm" in out and "src/x.py" in out and "report no-change" in out and "build on that branch" in out

def test_mixed_batch_uses_each_commit_and_ignores_prompt_examples(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"remote": lane()})
    run = st.load("run")
    _bf1095filebatch_point_root(st.root, run)
    from swarm.core import gates, reviews
    from swarm.core.landing import ready
    monkeypatch.setattr(ready.config, "has_checkout", lambda spec: False)
    monkeypatch.setattr(reviews, "lands_only_prose", lambda cwd, tid, body: "commit: aaaaaaa" in body)
    monkeypatch.setattr(gates, "requeue_once", lambda *a: None)
    brief = "## 1. rv-doc (a..b)\ncommit: aaaaaaa\n## 2. rv-code (a..c)\ncommit: bbbbbbb\n## 3. rv-skip (a..d)\n"
    log = "rvb-x.remote.log"
    (st.root / "out" / log).write_text("VERDICT rv-doc: land\nVERDICT rv-code: land\nVERDICT rv-skip: land | fix | drop\n")
    run.report_review({"id": "rvb-x", "brief": brief, "cwd": str(tmp_path)}, log)
    assert [ready.verdict("rv", t, root=st.root) for t in ("doc", "code", "skip")] == ["land", "none", "none"]


def test_rbb_batch_id_fits_the_id_pattern_for_a_repo_name_with_uppercase(tmp_path):
    from swarm import cli as sw
    from swarm.core import groom
    brs = [("lane/a-swarm", "main"), ("lane/b-swarm", "main")]
    up = groom._rbb_batch_id(tmp_path / "Waterfront", brs)
    low = groom._rbb_batch_id(tmp_path / "waterfront", brs)
    assert up == low and not sw.id_err(up) and up.startswith("rbb-waterfront-"), up
