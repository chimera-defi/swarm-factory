"""Batch queued work by file: groom file/rv merges, prompt names branches."""
import os, re, time

from conftest import git, healthy_host, lane, mkrepo, point_root
from swarm.core import prompt as P


def _setup(swarm_stack, tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_COPY_ACTS", "1")
    st = swarm_stack({"plain": lane(), "two": lane(gateway="other")}, repos={"parallel": True, "parallel_max": 4})
    from swarm import ops_loop  # noqa: F401 (wires the groom)
    from swarm.core import groom
    (st.root / "queue-merged").mkdir(exist_ok=True)
    return groom, st, mkrepo(tmp_path / "repo")


def _brief(root, tid, cwd, body, extra="", age=120):
    p = root / "queue" / f"{tid}.md"
    p.write_text(f"cwd: {cwd}\nlane: any\nby: alice\n{extra}{body}\n")
    os.utime(p, (time.time() - age,) * 2)
    return p


def test_groom_file_merge_folds_only_overlapping_write_sets_and_keeps_special_briefs(swarm_stack, tmp_path, monkeypatch):
    groom, st, repo = _setup(swarm_stack, tmp_path, monkeypatch); root = st.root
    _brief(root, "hunt-a-20261228", repo, "Edit src/x.py and run the narrow test.")
    _brief(root, "hunt-b-20261228", repo, "Change src/x.py for the fix.")
    _brief(root, "hunt-c-20261228", repo, "Edit src/y.py alone.")
    _brief(root, "hunt-sens-20261228", repo, "Edit src/x.py.", extra="privacy: private\n")
    _brief(root, "bf-owner", repo, "Edit src/x.py.")
    _brief(root, "hunt-pin-20261228", repo, "Edit src/x.py.").write_text(f"cwd: {repo}\nlane: plain\nby: alice\nEdit src/x.py.\n")
    _brief(root, "hunt-after-20261228", repo, "Edit src/x.py.", extra="after: dep\n")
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
    groom, st, repo = _setup(swarm_stack, tmp_path, monkeypatch); root = st.root; tips = {}
    for name, path in (("a", "src/x.py"), ("b", "src/x.py"), ("c", "src/y.py")):
        git(repo, "checkout", "-qb", f"lane/{name}-swarm", "main"); (repo / "src").mkdir(exist_ok=True)
        (repo / path).write_text(name + "\n"); git(repo, "add", path); git(repo, "commit", "-qm", name)
        tips[name] = git(repo, "rev-parse", "HEAD").strip(); git(repo, "checkout", "-q", "main")
    base = git(repo, "rev-parse", "main").strip()
    for name in ("a", "b", "c"):
        _brief(root, f"rv-{name}-1", repo, f"First review of commits {base[:10]}..HEAD in this repo. VERDICT: land | fix | drop",
               extra=f"repo: {repo}\ncommit: {tips[name]}\npri: 7\n")
    _brief(root, "rv2-a-1", repo, "Second review.", extra=f"repo: {repo}\ncommit: {tips['a']}\npri: 7\n")
    groom.groom(root, False, {"auto": ["file"]})
    queued = sorted(p.stem for p in (root / "queue").glob("*.md")); rvb = [t for t in queued if t.startswith("rvb-")]
    assert len(rvb) == 1 and not {"rv-a-1", "rv-b-1"} & set(queued), queued
    assert {"rv-c-1", "rv2-a-1"} <= set(queued), "non-overlap and rv2 stay queued"
    text = (root / "queue" / f"{rvb[0]}.md").read_text()
    assert re.search(r"^## \d+\. rv-a-1 \(", text, re.M) and re.search(r"^## \d+\. rv-b-1 \(", text, re.M)
    assert "VERDICT rv-a-1:" in text and "VERDICT rv-b-1:" in text


def test_report_review_writes_a_per_member_log_so_ready_verdict_sticks(swarm_stack, tmp_path, monkeypatch):
    groom, st, repo = _setup(swarm_stack, tmp_path, monkeypatch); root = st.root; run = st.load("run"); point_root(root, run)
    from swarm.core.landing import ready
    ready._STATES.clear()
    (root / "out" / "rvb-repo-abc.free.log").write_text(
        "## 1. rv-a-1 (a..b)\nVERDICT rv-a-1: land\n## 2. rv-b-1 (a..c)\nVERDICT rv-b-1: fix first\nVERDICT rv-c-1: land\n")
    got = run.report_review({"id": "rvb-repo-abc", "brief": "## 1. rv-a-1 (a..b)\n## 2. rv-b-1 (a..c)\n"}, "rvb-repo-abc.free.log")
    assert got and "rv-a-1 land" in got
    assert (ready.verdict("rv", "a-1", root=root), ready.verdict("rv", "b-1", root=root), ready.verdict("rv", "c-1", root=root)) == ("land", "drop", "none")


def test_batched_land_from_a_lane_without_checkout_is_a_note_only(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"subq": lane(gateway="subq"), "two": lane(gateway="other")}); root = st.root; run = st.load("run"); point_root(root, run)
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
    swarm_stack({"free": lane()}); repo = mkrepo(tmp_path / "repo"); (repo / "src").mkdir(); git(repo, "checkout", "-qb", "lane/fix-swarm", "main")
    (repo / "src" / "x.py").write_text("x = 1\n"); git(repo, "add", "src/x.py"); git(repo, "commit", "-qm", "fix x")
    git(repo, "checkout", "-q", "main"); monkeypatch.setattr(P._config, "load", lambda: {})
    out, _ = P.wrap("job-1", f"cwd: {repo}\nlane: any\npaths: src/x.py\nMake the change.\n", "build", "free", {"model": "test/model"}, cwd=str(repo))
    assert "lane/fix-swarm" in out and "src/x.py" in out and "report no-change" in out and "build on that branch" in out

def test_mixed_batch_uses_each_commit_and_ignores_prompt_examples(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"remote": lane()})
    run = st.load("run")
    point_root(st.root, run)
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
