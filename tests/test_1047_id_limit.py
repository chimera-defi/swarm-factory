"""ASKS 1047: ids the swarm derives from other ids stay inside cli.py's ID_RE (81 chars, no '--')."""
import subprocess



def test_derived_ids_fit_and_keep_prefix_suffix_and_identity():
    from swarm import cli as sw
    from swarm.core import paths
    fam = "rb-sample-long-project-checkout-res-" + "x" * 60
    for pre, suf in (("rv-", ""), ("rv2-", ""), ("rb-", ""), ("fx-", ""), ("res-", ""),
                     ("", "-cont"), ("", "-retry"), ("", "-rq"), ("", "-again2")):
        rid = paths.fit_id(pre, fam, suf)
        assert not sw.id_err(rid), (pre, suf, len(rid), rid)
        assert rid.startswith(pre) and rid.endswith(suf), (rid, pre, suf)
        assert rid == paths.fit_id(pre, fam, suf)
    a, b = fam[:-1] + "a", fam[:-1] + "b"
    assert paths.fit_id("rv-", a) != paths.fit_id("rv-", b)
    assert paths.fit_id("rv-", "short") == "rv-short"
    pair = paths.fit_parts_id("rb-", "sample-long-project-checkout", "res-fx-sec-sample-long-project-checkout-t122902")
    assert not sw.id_err(pair), pair
    assert pair.endswith("-res-fx-sec-sample-long-project-checkout-t122902"), pair


def test_long_review_ids_generated_and_matched():
    from swarm import cli as sw
    from swarm.core import paths
    fam = "long-branch-family-" + "x" * 70
    rv = paths.fit_id("rv-", fam)
    rv2 = paths.fit_id("rv2-", fam)
    retry = paths.review_retry_id(fam)
    for rid in (rv, rv2, retry):
        assert not sw.id_err(rid), (rid, len(rid))
    assert paths.review_stem_matches(rv, fam) and paths.review_stem_matches(rv2, fam, "rv2-")
    assert paths.review_stem_matches(retry, fam) and paths.review_retry_tail(retry, fam) == "-rq"
    assert any(rv.startswith(s) for s in paths.review_starts(fam))


def test_groom_queues_a_long_branch_review_with_a_legal_id(tmp_path, monkeypatch):
    from swarm.core import settings
    from swarm.core.landing import ready as land_ready
    from swarm import ops_loop
    ENV = ["-c", "user.name=t", "-c", "user.email=t@t"]
    r, root = tmp_path / "repo", tmp_path / "swarm"; r.mkdir()
    for d in ("done", "queue", "queue-merged", "taken", "out", "work"): (root / d).mkdir(parents=True)
    g = lambda *a: subprocess.run(["git", "-C", str(r), *ENV, *a], capture_output=True, text=True, check=True).stdout.strip()
    g("init", "-q", "-b", "main"); g("commit", "-q", "--allow-empty", "-m", "start")
    tid = "a-very-long-branch-family-" + "x" * 70
    (r / "f").write_text("1\n"); g("add", "f"); g("commit", "-qm", "f"); g("branch", f"lane/{tid}-swarm")
    g("checkout", "-q", f"lane/{tid}-swarm")
    (r / "g").write_text("new\n"); g("add", "g"); g("commit", "-qm", "g"); tip = g("rev-parse", "HEAD")
    g("checkout", "-q", "main")
    for m in (land_ready, ops_loop): monkeypatch.setattr(m, "ROOT", root)
    monkeypatch.setattr(land_ready, "LANDED_F", root / "landed.txt"); monkeypatch.setattr(land_ready, "LANDED", set())
    (root / "STATUS.tsv").write_text(f"12:00Z\tx\t{tid}\tok\tcommits=1\t2026-12-23T12:00Z\n")
    rows = land_ready.rows([str(r)])
    (root / "LAND_READY.tsv").write_text("".join("\t".join(x[:7]) + "\n" for x in rows if x[1] == f"lane/{tid}-swarm"))
    monkeypatch.setattr(ops_loop.sw, "load", lambda: {"landing": {}}); monkeypatch.setattr(ops_loop, "DRY", False)
    monkeypatch.setattr(ops_loop, "_groom_repos", lambda *a: {"repo": [str(r)]}); monkeypatch.setattr(ops_loop, "_groom_mains", lambda *a: ([], []))
    monkeypatch.setattr(ops_loop, "landed_branch", lambda *a: False)
    monkeypatch.setattr(ops_loop.swarm_run, "batched_reviews", lambda: set())
    made = []
    monkeypatch.setattr(ops_loop, "add_brief", lambda rid, text: made.append(rid) or True)
    ops_loop.groom_unreviewed({})
    from swarm import cli as sw
    assert made and not sw.id_err(made[0]), made
    assert made[0].startswith("rv-") and len(made[0]) <= 81, made
