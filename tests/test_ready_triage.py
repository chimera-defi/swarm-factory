# merged from test_ready_triage_1229.py
"""per-owner READY triage recommends land or drop and cites the merge sha already on the default branch."""
import argparse

from conftest import git, mkrepo
from swarm.addons import land_share as L
from swarm.core.landing import proof


def _branch(repo, name, path, text):
    git(repo, "checkout", "-q", "-b", name, "main")
    (repo / path).write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-qm", name)
    tip = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    return tip


def test_triage_recommends_land_drop_with_merge_shas_and_owner(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(proof, "ROOT", tmp_path / "proof-state")

    _branch(repo, "lane/land-swarm", "land.txt", "land\n")

    _branch(repo, "lane/merged-swarm", "merged.txt", "merged\n")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge merged", "lane/merged-swarm")
    merge_sha = git(repo, "rev-parse", "HEAD").strip()

    ff_tip = _branch(repo, "lane/ff-swarm", "ff.txt", "ff\n")
    git(repo, "merge", "--ff-only", "-q", "lane/ff-swarm")
    git(repo, "checkout", "-q", "-b", "lane/same-swarm", merge_sha)
    (repo / "same.txt").write_text("same\n"); git(repo, "add", "same.txt"); git(repo, "commit", "-qm", "same branch")
    git(repo, "checkout", "-q", "main")
    (repo / "same.txt").write_text("same\n"); git(repo, "add", "same.txt"); git(repo, "commit", "-qm", "same main")
    same_main = git(repo, "rev-parse", "HEAD").strip()

    cherry_tip = _branch(repo, "lane/cherry-swarm", "cherry.txt", "cherry\n")
    git(repo, "cherry-pick", "-x", cherry_tip)
    cherry_main = git(repo, "rev-parse", "HEAD").strip()

    _branch(repo, "lane/dl-swarm", "dl.txt", "dl\n")
    git(repo, "merge", "--no-ff", "-q", "-m", "merge dl", "lane/dl-swarm")
    dl_sha = git(repo, "rev-parse", "HEAD").strip()
    (root / "dropped.tsv").write_text(
        f"lane/void-swarm\tsuperseded-by:other-swarm\t\nlane/dl-swarm\tlanded:{dl_sha}\t\n")

    branches = [(str(repo), b) for b in (
        "lane/land-swarm", "lane/merged-swarm", "lane/ff-swarm", "lane/same-swarm",
        "lane/cherry-swarm", "lane/dl-swarm", "lane/void-swarm", "lane/missing-swarm")]
    got = {r["branch"]: r for r in L.triage_ready(root, branches, owners={"owner-a": [repo.name]})}

    assert got["lane/land-swarm"] == {"owner": "owner-a", "repo": "repo", "branch": "lane/land-swarm",
                                                     "tip": git(repo, "rev-parse", "lane/land-swarm").strip(),
                                                     "recommend": "land", "merge_sha": "",
                                                     "reason": "tip %s not on main" % git(repo, "rev-parse", "lane/land-swarm").strip()[:9]}
    for b, sha in (("lane/merged-swarm", merge_sha), ("lane/ff-swarm", ff_tip), ("lane/same-swarm", same_main),
                   ("lane/cherry-swarm", cherry_main), ("lane/dl-swarm", dl_sha)):
        assert got[b]["recommend"] == "drop", got[b]
        assert got[b]["merge_sha"] == sha, got[b]
        assert sha[:9] in got[b]["reason"] or sha in got[b]["reason"], got[b]
    assert got["lane/void-swarm"]["recommend"] == "drop" and "superseded-by:other-swarm" in got["lane/void-swarm"]["reason"]
    assert got["lane/missing-swarm"]["recommend"] == "drop" and "not found" in got["lane/missing-swarm"]["reason"]
    assert all(r["owner"] == "owner-a" and r["repo"] == "repo" for r in got.values())


def test_land_ready_triage_flag_prints_the_header_and_rows(tmp_path, monkeypatch, capsys):
    from swarm import cli
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(L, "triage_ready", lambda root, *a, **k: [
        {"owner": "owner-a", "repo": "repo", "branch": "lane/land-swarm", "tip": "a" * 40,
         "recommend": "land", "merge_sha": "", "reason": "tip aaaaaaaaa not on main"}])
    cli.cmd_land_ready(argparse.Namespace(triage=True))
    out = capsys.readouterr().out.splitlines()
    assert out == ["owner\trepo\tbranch\ttip\trecommend\tmerge_sha\treason",
                   "owner-a\trepo\tlane/land-swarm\t" + "a" * 40 + "\tland\t\ttip aaaaaaaaa not on main"]
