"""Regression test for f1223-12: tested branches in non-auto repos get a landing brief."""
import json, pathlib, time

from conftest import git, mkrepo
from swarm.addons import land_share as L


def _setup(tmp_path):
    """Local (non-auto) repo: main + a lane branch ahead; train row marked tested; no review brief."""
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-qb", "lane/w-swarm")
    (repo / "w.txt").write_text("w\n")
    git(repo, "add", "w.txt")
    git(repo, "commit", "-qm", "work w")
    git(repo, "checkout", "-q", "main")
    main = git(repo, "rev-parse", "HEAD").strip()
    tip = git(repo, "rev-parse", "lane/w-swarm").strip()
    root = tmp_path / "swarm"
    root.mkdir()
    (root / "out").mkdir()
    (root / "STATUS.tsv").write_text("10:00Z\tplain\tw\tok\ncommits=1 sha=%s\n" % tip)
    (root / "train.json").write_text(json.dumps({
        "branches": {"lane/w-swarm": {
            "state": "tested", "repo": str(repo), "src": tip, "candidate": "lane/w-swarm",
            "train": "lane/w-train", "job_tid": "w", "tid": "w", "tested": tip, "base": main,
        }},
    }))
    return root


def test_tested_non_auto_branch_without_a_review_gets_an_owner_row(tmp_path):
    """A tested branch in a non-auto (local) repo with no review brief must surface as 'owner needed'
    so the landing pass can queue it an owner-PR brief; previously it was blocked at 'awaiting review'
    and never got a brief, so nothing landed it."""
    root = _setup(tmp_path)
    conf = {"landing": {}, "repos": {}}
    scan = L.tested(str(root), time.time(), conf)
    assert scan["counts"].get("owner needed") == 1, scan["counts"]
    rows = scan["rows"]
    assert rows, rows
    branch = next(iter(rows.values()))[0]
    assert branch["info"] == "lane/w-swarm" and branch["tested"] is True and branch["rule"] == "local", branch
