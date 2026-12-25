"""Land owners: who gets an automatic job that may merge a repo."""
import time

from conftest import git, mkrepo
import land_share as L


def _tested(tmp_path, monkeypatch, cfg):
    repo, root = mkrepo(tmp_path / "repo"), tmp_path / "swarm"
    (root / "queue").mkdir(parents=True)
    git(repo, "remote", "add", "origin", "https://github.com/someone/else.git")
    monkeypatch.setattr(L.config, "load", lambda *a, **k: cfg(repo))
    now = time.time()
    table = [{"repo": str(repo), "name": repo.name, "wait": [{"info": "lane/w-swarm", "at": now - 8 * 3600}],
              "oldest": now - 8 * 3600, "since_h": None, "discarded": 0}]
    made = []

    def add(bid, text):
        (root / "queue" / f"{bid}.md").write_text(text)
        made.append(text)
        return True

    return lambda later=0: L.owners(root, table, {str(repo): "main"}, now + later, add), made


def test_one_land_owner_per_ruled_repo(tmp_path, monkeypatch):
    owners, made = _tested(tmp_path, monkeypatch, lambda repo: {"landing": {"pr_only": [str(repo)]}, "repos": {"public": [repo.name]}})
    assert len(owners()) == 1 and not owners(60)   # the queued owner holds the repo slot
    assert "lane/w-swarm" in made[0]


def test_no_land_owner_for_a_repo_without_a_landing_rule(tmp_path, monkeypatch):
    owners, made = _tested(tmp_path, monkeypatch, lambda repo: {"landing": {}, "repos": {}})
    assert not owners() and not made


def test_auto_repo_skips_clean_merge_until_conflict(tmp_path, monkeypatch):
    repo, root = mkrepo(tmp_path / "repo"), tmp_path / "swarm"
    (root / "queue").mkdir(parents=True)
    git(repo, "remote", "add", "origin", "https://github.com/someone/else.git")
    git(repo, "checkout", "-qb", "lane/clean-swarm")
    (repo / "b.txt").write_text("clean\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "clean")
    git(repo, "checkout", "-q", "main")
    git(repo, "checkout", "-qb", "lane/conflict-swarm")
    (repo / "a.txt").write_text("branch\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "conflict")
    git(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("main\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "main edit")
    monkeypatch.setattr(L.config, "load", lambda *a, **k: {"landing": {"auto": [str(repo)]}, "repos": {}})
    now, made = time.time(), []
    add = lambda bid, text: ((root / "queue" / f"{bid}.md").write_text(text), made.append(text), True)[-1]
    row = lambda br: [{"repo": str(repo), "name": repo.name, "wait": [{"info": br, "at": now - 8 * 3600}],
                       "oldest": now - 8 * 3600, "since_h": None, "discarded": 0}]
    assert not L.owners(root, row("lane/clean-swarm"), {str(repo): "main"}, now, add) and not made
    assert len(L.owners(root, row("lane/conflict-swarm"), {str(repo): "main"}, now, add)) == 1
    assert "lane/conflict-swarm" in made[0]


def test_a_finished_job_is_judged_again_only_when_the_answer_can_change(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-qb", "lane/w-swarm")
    (repo / "b.txt").write_text("work\n")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-qm", "work")
    git(repo, "checkout", "-q", "main")
    asked, judge, seen = [], L.judge, {}
    monkeypatch.setattr(L, "judge", lambda *a: asked.append(1) or judge(*a))

    def ask(why=None):
        unit = {"jobs": ["w"], "sha": ""}
        got = L.judge_once(str(repo), "main", "w", unit, why, tmp_path, L.lp.revs(str(repo), ["refs/heads/main", *L.names("w", unit)]), {}, seen)
        return got[0], len(asked)

    def main_moves():
        git(repo, "commit", "-q", "--allow-empty", "-m", "next")

    assert ask() == ("waiting", 1) and ask() == ("waiting", 2)   # waiting work is always asked again
    assert ask("void") == ("dropped", 3) and ask("void") == ("dropped", 3)
    main_moves()
    assert ask("void") == ("dropped", 4)
    git(repo, "merge", "-q", "--no-ff", "-m", "land", "lane/w-swarm")
    assert ask("void") == ("landed", 5)
    main_moves()
    assert ask("void") == ("landed", 5)   # landed stays landed


def test_discarded_tokens_skip_branches_whose_drop_reason_says_landed(tmp_path):
    import sqlite3
    root = tmp_path / "swarm"; root.mkdir()
    (root / "dropped.tsv").write_text("lane/lost-job-swarm\toperator: gone\nlane/landed-job-swarm\tlanded:abc123\nlane/onmain-job-swarm\treworked port on main\n")
    db = root / "telemetry.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (job TEXT, repo TEXT, tokens_in INTEGER, tokens_out INTEGER)")
    con.executemany("INSERT INTO jobs VALUES (?,?,?,?)", [("lost-job", "repox", 500, 0), ("landed-job", "repox", 900, 0), ("onmain-job", "repox", 300, 0)])
    con.commit(); con.close()
    repos = {"repox": [{"key": "lost-job", "state": "dropped"}, {"key": "landed-job", "state": "dropped"}, {"key": "onmain-job", "state": "lost"}]}
    got = L.discarded_tokens(root, repos)
    assert got == {"repox": 500}, got
