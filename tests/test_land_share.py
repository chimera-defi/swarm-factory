"""Land owners: who gets an automatic job that may merge a repo."""
import os, time

from conftest import git, mkrepo
from swarm.addons import land_share as L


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


def test_a_repo_whose_remote_is_listed_is_never_merged(tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "repo"); git(repo, "remote", "add", "origin", "https://git.example/Their-Org/repo.git")
    rule = lambda landing: L.policy(str(repo), landing, {}, time.time())
    assert rule({"auto": [str(repo)]}) == "auto" and rule({"auto": [str(repo)], "no_merge": ["their-org"]}) == "no-merge"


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


def test_land_brief_keeps_host_pin_with_reason_and_runs_tests_on_a_box(tmp_path, monkeypatch):
    owners, made = _tested(tmp_path, monkeypatch, lambda repo: {"landing": {"pr_only": [str(repo)]}, "repos": {"public": [repo.name]}})
    assert owners()
    text = made[0]
    assert "where: host" in text and "host_why: merging into this repo's local main" in text
    assert "run the tests for what changed on a box when the repo allows it" in text
    assert "needs no rerun only when the rebase leaves it on the base the train tested" in text
    assert "merge visibly" in text


def test_land_brief_batches_repo_deploys_instead_of_deploying_per_merge(tmp_path, monkeypatch):
    owners, made = _tested(tmp_path, monkeypatch, lambda repo: {"landing": {"pr_only": [str(repo)]}, "repos": {}})
    assert owners()
    text = made[0]
    assert "merge every branch you will merge in this job first, then deploy once for the batch" in text
    assert "never deploy or restart per branch" in text


def test_land_brief_hands_open_pr_to_next_pass_without_waiting(tmp_path, monkeypatch):
    owners, made = _tested(tmp_path, monkeypatch, lambda repo: {"landing": {"pr_only": [str(repo)]}, "repos": {}})
    assert owners()
    text = made[0]
    for step in ("--watch", "wait for ci", "watch checks", "wait for checks"):
        assert step not in text.lower()
    opening, later = text.split("PR already open at job start:")
    assert "gh pr create" in opening and "report the PR URL and head SHA" in opening
    assert "end the job immediately" in opening and "next land pass" in opening
    assert "gh pr merge" not in opening and "git worktree remove" not in opening
    assert "check once" in later and "every check passes" in later
    assert "gh pr merge" in later and "--match-head-commit" in later
    assert '--subject \"Merge <branch>\"' in later and "name every lane branch in that merge subject" in later
    assert "After a verified merge" in later and "git worktree remove" in later
    assert "review by a model other than" in text and "git merge --no-ff" in text


def _auto_root(tmp_path, monkeypatch):
    repo, root = mkrepo(tmp_path / "repo"), tmp_path / "swarm"
    (root / "queue").mkdir(parents=True); (root / "done").mkdir()
    git(repo, "remote", "add", "origin", "https://github.com/someone/else.git")
    git(repo, "checkout", "-qb", "lane/w-swarm")
    (repo / "w.txt").write_text("w\n"); git(repo, "add", "w.txt"); git(repo, "commit", "-qm", "w")
    git(repo, "checkout", "-q", "main")
    monkeypatch.setattr(L.config, "load", lambda *a, **k: {"landing": {"auto": [str(repo)]}, "repos": {}})
    now = time.time(); made = []
    add = lambda bid, text: ((root / "queue" / f"{bid}.md").write_text(text), made.append(bid), True)[-1]
    table = [{"repo": str(repo), "name": repo.name, "wait": [{"info": "lane/w-swarm", "at": now - 8 * 3600, "tested": True}],
              "oldest": now - 8 * 3600, "since_h": None, "discarded": 0}]
    return repo, root, now, made, add, table


def _finish(root, bid, state="ok"):
    (root / "queue" / f"{bid}.md").rename(root / "done" / f"{bid}.md")
    with open(root / "STATUS.tsv", "a") as fh: fh.write(f"2026-12-26T10:00Z\tplain\t{bid}\t{state}\tcommits=1 sha=abc1234\n")


def test_prep_brief_has_no_host_words_and_no_where_header(tmp_path, monkeypatch):
    from swarm.boxes import pins
    repo, root, now, made, add, table = _auto_root(tmp_path, monkeypatch)
    text = L.brief_prep(table[0] | {"wait": table[0]["wait"]}, "main")
    assert "where:" not in text and pins.host_tool_hit(text) is None, text
    assert L.owners(root, table, {str(repo): "main"}, now, add) == [made[0]] and made[0].startswith("landprep-")


def test_host_phase_follows_a_prep_that_rebased_and_tested(tmp_path, monkeypatch):
    repo, root, now, made, add, table = _auto_root(tmp_path, monkeypatch)
    L.owners(root, table, {str(repo): "main"}, now, add); prep = made[0]
    assert L.active_land(root) == {str(repo.resolve())} and not L.owners(root, table, {str(repo): "main"}, now + 60, add)
    _finish(root, prep)
    assert L.owners(root, table, {str(repo): "main"}, now + 7200, add) == [made[1]] and made[1].startswith("landhost-")
    host = (root / "queue" / f"{made[1]}.md").read_text()
    assert "where: host" in host and f"Prep job {prep} finished" in host and "pass and command for this branch at the exact current SHA" in host


def test_failed_prep_falls_back_to_the_full_host_landing(tmp_path, monkeypatch):
    repo, root, now, made, add, table = _auto_root(tmp_path, monkeypatch)
    L.owners(root, table, {str(repo): "main"}, now, add); prep = made[0]
    _finish(root, prep, "fail")
    assert L.owners(root, table, {str(repo): "main"}, now + 7200, add) == [made[1]] and made[1].startswith("landhost-")
    assert "where: host" in (root / "queue" / f"{made[1]}.md").read_text() and "Prep job" not in (root / "queue" / f"{made[1]}.md").read_text()
    assert "rebase on current" in (root / "queue" / f"{made[1]}.md").read_text()


def test_year_rollover_advances_from_december_host_phase_to_january_host(tmp_path, monkeypatch):
    import datetime as dt
    repo, root, _, made, add, table = _auto_root(tmp_path, monkeypatch)
    now = dt.datetime(2027, 1, 1, 0, 30, tzinfo=dt.timezone.utc).timestamp()
    table[0]["wait"][0]["at"] = now - 8 * 3600
    old = root / "done" / f"landhost-{repo.name}-12312300.md"
    old.write_text("old host brief\n")
    (root / "queue" / f"landprep-{repo.name}-01010000.md").write_text("prep\n")
    _finish(root, f"landprep-{repo.name}-01010000")
    host_stamp = dt.datetime(2026, 12, 31, 23, 0, tzinfo=dt.timezone.utc).timestamp()
    os.utime(old, (host_stamp, host_stamp))
    prep = root / "done" / f"landprep-{repo.name}-01010000.md"
    os.utime(prep, (now, now))
    assert L.owners(root, table, {str(repo): "main"}, now, add) == [made[0]] and made[0].startswith("landhost-")


def test_host_brief_names_live_hook_files_not_the_settings_file(tmp_path, monkeypatch):
    import json
    from swarm.core import brief as B
    repo, root, now, made, add, table = _auto_root(tmp_path, monkeypatch)
    hook = repo / "scripts" / "pre-commit.sh"
    hook.parent.mkdir()
    hook.write_text("")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"command": f"python3 -I {hook}"}]}]}}))
    monkeypatch.setenv("SWARM_CLAUDE_SETTINGS", str(settings))
    text = L.brief(table[0], "main")
    assert "scripts/pre-commit.sh" in text and "settings.json" not in text and "~/.claude" not in text
    assert B.unreadable_host_error("privacy: private\n" + text) == "", text


def test_cycle_orders_legacy_8_digit_and_new_12_digit_stamps_by_time(tmp_path):
    import datetime as dt
    root = tmp_path / "swarm"
    (root / "done").mkdir(parents=True)
    old = root / "done" / "landprep-repo-12312300.md"
    old.write_text("old\n")
    old_t = dt.datetime(2026, 12, 31, 23, 0, tzinfo=dt.timezone.utc).timestamp()
    os.utime(old, (old_t, old_t))
    new = root / "done" / "landhost-repo-202701010030.md"
    new.write_text("new\n")
    new_t = dt.datetime(2027, 1, 1, 0, 30, tzinfo=dt.timezone.utc).timestamp()
    os.utime(new, (new_t, new_t))
    assert [kind for _, kind, _ in L._cycle(root, "repo")] == ["landprep", "landhost"]
    later8 = root / "done" / "landprep-repo-01010130.md"
    later8.write_text("newer 8\n")
    os.utime(later8, (new_t + 3600, new_t + 3600))
    assert [pid for _, _, pid in L._cycle(root, "repo")] == ["landprep-repo-12312300", "landhost-repo-202701010030", "landprep-repo-01010130"]


def test_land_ids_fit_the_id_pattern_for_a_repo_name_with_uppercase(tmp_path, monkeypatch):
    from swarm import cli as sw
    repo, root = mkrepo(tmp_path / "Waterfront"), tmp_path / "swarm"
    (root / "queue").mkdir(parents=True)
    git(repo, "remote", "add", "origin", "https://github.com/someone/else.git")
    monkeypatch.setattr(L.config, "load", lambda *a, **k: {"landing": {"pr_only": [str(repo)]}, "repos": {}})
    now = time.time()
    table = [{"repo": str(repo), "name": repo.name, "wait": [{"info": "lane/w-swarm", "at": now - 8 * 3600}],
              "oldest": now - 8 * 3600, "since_h": None, "discarded": 0}]
    made = []
    add = lambda bid, text: ((root / "queue" / f"{bid}.md").write_text(text), made.append(bid), True)[-1]
    assert L.owners(root, table, {str(repo): "main"}, now, add)
    assert made and all(not sw.id_err(b) for b in made), made
    assert all("waterfront" in b and "Waterfront" not in b for b in made), made
