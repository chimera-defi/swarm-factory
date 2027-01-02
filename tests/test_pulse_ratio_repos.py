"""Pulse token-ratio commit and good-line counts across the project repos named by lands."""
import datetime as dt
import sqlite3
import subprocess

from conftest import commit_file, git, mkrepo

from swarm.addons import pulse

UTC = dt.timezone.utc


def _amend_base(repo, when, marker):
    (repo / marker).write_text(marker + "\n")
    git(repo, "add", marker)
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    git(repo, "commit", "--amend", "--no-edit", env=e)


def _ratio_db():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE lands (ts TEXT, outcome TEXT, job_row_id TEXT, repo TEXT)")
    con.execute("""CREATE TABLE jobs (id TEXT, model_key TEXT, model_res TEXT, model TEXT, tok_in_fresh INTEGER, where_run TEXT,
                   tok_cache_read INTEGER, tok_cache_combined INTEGER, tokens_in INTEGER, tok_cache_write INTEGER,
                   tok_output INTEGER, tok_reasoning INTEGER, tokens_out INTEGER, ended TEXT)""")
    con.execute("CREATE TABLE claude_usage (day TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER, cache_read INTEGER, cache_write INTEGER)")
    return con


def test_ratio_keep_rules_use_configured_workspace_and_extra_local_repos(tmp_path):
    ws = tmp_path / "workspace"; ws.mkdir()
    extra = tmp_path / "extra" / "paper-extra"; extra.mkdir(parents=True)
    book = tmp_path / "hidden-book"; book.mkdir()
    (ws / "hidden-book").symlink_to(book, target_is_directory=True)
    swarm = tmp_path / "swarm"
    cfg = {"repos": {"workspace": str(ws), "extra_private": [str(extra)], "private": ["hidden-book"]}}
    github = "https://github.com/example/project.git"
    assert pulse._ratio_keep(swarm, swarm, cfg, "")
    assert pulse._ratio_keep(ws / "local", swarm, cfg, "")
    assert pulse._ratio_keep(tmp_path / "outside", swarm, cfg, github)
    assert pulse._ratio_keep(tmp_path / "outside", swarm, cfg, "git@github.com:example/project.git")
    assert pulse._ratio_keep(extra, swarm, cfg, "")
    assert pulse._ratio_keep(book, swarm, cfg, "")
    assert not pulse._ratio_keep(tmp_path / "outside", swarm, cfg, "")
    assert not pulse._ratio_keep(ws / "shared" / "local", swarm, cfg, "")
    assert not pulse._ratio_keep(ws / "rivet-gg-x" / "local", swarm, cfg, "")
    assert not pulse._ratio_keep(tmp_path / "mirror" / "public", swarm, cfg, github)
    assert not pulse._ratio_keep(ws / "swarm-factory", swarm, cfg, github)
    assert pulse._ratio_url_key("https://git@github.com/example/project.git") == "https://github.com/example/project"
    assert pulse._ratio_url_key("git@github.com:example/project.git") == "github.com:example/project"

    real_ws = tmp_path / "real-workspace"; real_ws.mkdir()
    link_ws = tmp_path / "link-workspace"; link_ws.symlink_to(real_ws, target_is_directory=True)
    linked_cfg = {"repos": {"workspace": str(link_ws), "extra_private": [], "private": []}}
    assert pulse._ratio_keep(real_ws / "local", swarm, linked_cfg, "")


def test_ratio_scan_days_starts_at_the_oldest_needed_day_without_an_extra_day():
    now = dt.datetime(2026, 12, 29, 12, tzinfo=UTC)
    assert pulse._ratio_scan_days(now, ["2026-12-29"]) == 0
    assert pulse._ratio_scan_days(now, ["2026-12-23", "2026-12-29"]) == 6


def test_ratio_counts_two_fixture_repos_once_with_one_clone_and_reuses_the_day_cache(tmp_path, monkeypatch):
    """Two landed project repos count their commits/source lines together; a clone of one adds a landed job but no second commit count."""
    now = dt.datetime(2026, 12, 29, 12, tzinfo=UTC)
    day = "2026-12-26"
    base = dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp()
    at = dt.datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp()
    ws = tmp_path / "workspace"; ws.mkdir()
    swarm = mkrepo(tmp_path / "swarm")
    _amend_base(swarm, base, "swarm-root")

    repo_a = mkrepo(tmp_path / "external" / "repo-a")
    _amend_base(repo_a, base, "repo-a-root")
    git(repo_a, "remote", "add", "origin", "https://github.com/example/repo-a.git")
    (repo_a / "docs.md").write_text("alpha docs\n")
    git(repo_a, "add", "docs.md")
    commit_file(repo_a, "src/a.py", "alpha-one\nalpha-two\n", "add a source", at)

    repo_b = mkrepo(ws / "repo-b")
    _amend_base(repo_b, base, "repo-b-root")
    commit_file(repo_b, "src/b.py", "beta-one\nbeta-two\n", "add b source", at + 120)

    clone = tmp_path / "external" / "repo-a-clone"
    subprocess.run(["git", "clone", "-q", str(repo_a), str(clone)], check=True)
    git(clone, "remote", "set-url", "origin", "https://github.com/example/renamed-clone.git")

    con = _ratio_db()
    for i, repo in enumerate((repo_a, repo_b, clone)):
        con.execute("INSERT INTO lands (ts, outcome, job_row_id, repo) VALUES (?, NULL, ?, ?)", (day + "T13:00Z", f"j{i}", str(repo / ".git")))
    con.execute("INSERT INTO claude_usage VALUES (?, ?, ?, ?, ?, ?)", (day, "claude-sonnet-5-6", 12000, 0, 0, 0))
    cfg = {"repos": {"workspace": str(ws), "public": [], "safe": [], "private": [], "extra_private": []}}

    rows = pulse.ratio_day_rows(con, swarm, now, cfg)
    assert "deduped default branches of project repos" in rows[0]
    block = next(x for x in rows if x.startswith("-- day 2026-12-26"))
    line = next(x for x in block.splitlines() if x.strip().startswith("claude:all"))
    assert "landed 3" in line
    assert "tok/landed 4k" in line
    assert "tok/commit 6k" in line
    assert "tok/goodline 3k" in line
    assert (swarm / pulse.RATIO_CACHE_FILE).exists()

    def no_scan(*args):
        raise AssertionError("an unchanged repo/day was scanned again")
    monkeypatch.setattr(pulse, "_merged_lines", no_scan)
    monkeypatch.setattr(pulse, "_good_lines_detail", no_scan)
    assert pulse.ratio_day_rows(con, swarm, now, cfg) == rows


def test_ratio_day_cache_rereads_a_partial_good_line_day_only_when_it_matures(tmp_path, monkeypatch):
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    commit_at = dt.datetime(2026, 12, 28, 23, tzinfo=UTC).timestamp()
    commit_file(repo, "src/new.py", "young-but-kept\n", "add young source", commit_at)
    day = "2026-12-28"
    days = [day, "2026-12-29"]
    first_now = dt.datetime(2026, 12, 29, 22, 30, tzinfo=UTC)
    calls = []
    real_detail = pulse._good_lines_detail
    def counting_detail(*args):
        calls.append(args)
        return real_detail(*args)
    monkeypatch.setattr(pulse, "_good_lines_detail", counting_detail)

    merged, good, partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], first_now, days)
    assert merged[day] == 1 and good[day] == 0 and day in partial
    assert len(calls) == 1
    pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], first_now, days)
    assert len(calls) == 1

    mature_now = dt.datetime(2026, 12, 29, 23, 0, 1, tzinfo=UTC)
    merged, good, partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], mature_now, days)
    assert len(calls) == 2
    assert merged[day] == 1 and good[day] == 1 and day not in partial


def test_ratio_day_cache_rescans_an_open_day_when_the_branch_head_moves(tmp_path, monkeypatch):
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    day = "2026-12-29"
    now = dt.datetime(2026, 12, 29, 12, tzinfo=UTC)
    first_at = dt.datetime(2026, 12, 29, 8, tzinfo=UTC).timestamp()
    second_at = dt.datetime(2026, 12, 29, 9, tzinfo=UTC).timestamp()
    commit_file(repo, "src/one.py", "one\n", "first", first_at)
    calls = []
    real_merged = pulse._merged_lines
    def counting_merged(*args):
        calls.append(args)
        return real_merged(*args)
    monkeypatch.setattr(pulse, "_merged_lines", counting_merged)
    merged, _good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], now, [day])
    assert merged[day] == 1 and len(calls) == 1
    pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], now, [day])
    assert len(calls) == 1
    commit_file(repo, "src/two.py", "two\n", "second", second_at)
    merged, _good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], now, [day])
    assert merged[day] == 2 and len(calls) == 2


def test_ratio_repos_dedupes_one_remote_url_across_independent_roots(tmp_path):
    """The remote-url half of the dedupe rule: two unrelated root histories at one origin count as one repo."""
    base = dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp()
    ws = tmp_path / "workspace"; ws.mkdir()
    swarm = mkrepo(tmp_path / "swarm")
    one = mkrepo(ws / "one")
    two = mkrepo(tmp_path / "two")
    _amend_base(one, base, "one-root")
    _amend_base(two, base, "two-root")
    url = "https://github.com/example/same-project.git"
    for repo in (one, two):
        git(repo, "remote", "add", "origin", url)
    con = _ratio_db()
    for i, repo in enumerate((one, two)):
        con.execute("INSERT INTO lands (ts, outcome, job_row_id, repo) VALUES (?, NULL, ?, ?)", ("2026-12-26T13:00Z", f"j{i}", str(repo / ".git")))
    cfg = {"repos": {"workspace": str(ws), "public": [], "safe": [], "private": [], "extra_private": []}}
    repos = pulse._ratio_repos(con, swarm, "2026-12-26T00:00Z", cfg)
    assert len(repos) == 1
    assert repos[0][1] == url.removesuffix(".git")


def test_ratio_default_branch_matches_the_landing_local_remote_resolution(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/remotes/origin/main", base)
    git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    assert pulse._default_branch(repo) == "main"

    at = dt.datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp()
    origin_tip = commit_file(repo, "src/origin.py", "origin\n", "origin", at)
    git(repo, "update-ref", "refs/remotes/origin/main", origin_tip)
    git(repo, "reset", "--hard", base)
    assert pulse._default_branch(repo) == "origin/main"

    git(repo, "reset", "--hard", origin_tip)
    commit_file(repo, "src/local.py", "local\n", "local", at + 60)
    assert pulse._default_branch(repo) == "main"

    custom = mkrepo(tmp_path / "custom")
    git(custom, "branch", "-m", "main", "trunk")
    tip = git(custom, "rev-parse", "HEAD").strip()
    git(custom, "update-ref", "refs/remotes/origin/trunk", tip)
    git(custom, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    assert pulse._default_branch(custom) == "trunk"
    remote_tip = commit_file(custom, "src/remote.py", "remote\n", "remote", at)
    git(custom, "update-ref", "refs/remotes/origin/trunk", remote_tip)
    git(custom, "reset", "--hard", tip)
    assert pulse._default_branch(custom) == "origin/trunk"


def test_ratio_counts_repos_whose_local_default_is_master_or_the_checked_out_base(tmp_path):
    """A project repo is not dropped only because it has no local main: master and a checkout base branch are readable defaults."""
    at = dt.datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp()
    day = "2026-12-26"
    now = dt.datetime(2026, 12, 29, 12, tzinfo=UTC)
    repos = []
    for name, branch in (("master-repo", "master"), ("base-repo", "base-build")):
        repo = mkrepo(tmp_path / name)
        _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
        git(repo, "branch", "-m", "main", branch)
        commit_file(repo, f"src/{name}.py", "kept\n", "source", at)
        repos.append((repo, name))
    merged, good, _partial = pulse._ratio_git_counts(tmp_path / "cache", repos, now, [day])
    assert merged[day] == 2 and good[day] == 2


def test_ratio_day_cache_drops_a_closed_day_when_branch_history_is_rewritten(tmp_path):
    """A force-push/reset breaks the cached head chain, so commits that left the default branch no longer count."""
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    root = git(repo, "rev-parse", "HEAD").strip()
    at = dt.datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp()
    day = "2026-12-26"
    now = dt.datetime(2026, 12, 29, 12, tzinfo=UTC)
    commit_file(repo, "src/one.py", "one\n", "first", at)
    commit_file(repo, "src/two.py", "two\n", "second", at + 60)
    merged, _good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], now, [day])
    assert merged[day] == 2

    git(repo, "reset", "--hard", root)
    commit_file(repo, "src/replacement.py", "replacement\n", "replacement", at + 120)
    merged, _good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], now, [day])
    assert merged[day] == 1


def test_ratio_day_cache_reopens_a_closed_day_when_a_merge_brings_an_old_commit(tmp_path):
    """A commit merged after its UTC day was cached still counts on its commit day; its good line counts once it survives 24 h on the branch."""
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    days = ["2026-12-26", "2026-12-27", "2026-12-28", "2026-12-29"]
    git(repo, "checkout", "-b", "side")
    commit_file(repo, "src/older.py", "older-side\n", "older side source", dt.datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp())
    commit_file(repo, "src/late.py", "late-but-kept\n", "late side source", dt.datetime(2026, 12, 27, 23, tzinfo=UTC).timestamp())
    git(repo, "checkout", "main")

    first_now = dt.datetime(2026, 12, 28, 1, tzinfo=UTC)
    merged, good, partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], first_now, days)
    assert merged["2026-12-26"] == 0 and merged["2026-12-27"] == 0 and good["2026-12-27"] == 0

    merge_at = dt.datetime(2026, 12, 28, 12, tzinfo=UTC).timestamp()
    env = {"GIT_AUTHOR_DATE": f"@{int(merge_at)} +0000", "GIT_COMMITTER_DATE": f"@{int(merge_at)} +0000"}
    git(repo, "merge", "--no-ff", "-m", "land side", "side", env=env)
    merged_now = dt.datetime(2026, 12, 28, 13, tzinfo=UTC)
    merged, good, partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], merged_now, days)
    assert merged["2026-12-26"] == 1 and merged["2026-12-27"] == 1
    assert good["2026-12-27"] == 0 and "2026-12-27" in partial

    mature_now = dt.datetime(2026, 12, 29, 0, 30, tzinfo=UTC)
    merged, good, partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], mature_now, days)
    assert merged["2026-12-26"] == 1 and merged["2026-12-27"] == 1
    assert good["2026-12-27"] == 1 and "2026-12-27" not in partial


def test_ratio_day_cache_invalidates_the_previous_day_when_a_late_commit_changes_its_tip(tmp_path):
    """A side commit dated after a day's last commit matured but before its 24 h tip can change that earlier day's good-line survival."""
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    commit_file(repo, "src/a.py", "keep\nnewline\n", "day commit", dt.datetime(2026, 12, 26, 0, 30, tzinfo=UTC).timestamp())
    days = ["2026-12-26", "2026-12-27"]
    first_now = dt.datetime(2026, 12, 27, 1, tzinfo=UTC)
    _merged, good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], first_now, days)
    assert good["2026-12-26"] == 2

    git(repo, "checkout", "-b", "side")
    commit_file(repo, "src/a.py", "keep\n", "drop newline", dt.datetime(2026, 12, 27, 0, 10, tzinfo=UTC).timestamp())
    git(repo, "checkout", "main")
    merge_at = dt.datetime(2026, 12, 27, 2, tzinfo=UTC).timestamp()
    env = {"GIT_AUTHOR_DATE": f"@{int(merge_at)} +0000", "GIT_COMMITTER_DATE": f"@{int(merge_at)} +0000"}
    git(repo, "merge", "--no-ff", "-m", "land side", "side", env=env)
    after = dt.datetime(2026, 12, 27, 3, tzinfo=UTC)
    _merged, good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], after, days)
    assert good["2026-12-26"] == 1
    fresh_root = tmp_path / "fresh"; fresh_root.mkdir()
    _merged, fresh, _partial = pulse._ratio_git_counts(fresh_root, [(repo, "repo-key")], after, days)
    assert good == fresh


def test_ratio_day_cache_counts_a_commit_hidden_behind_an_older_dated_parent(tmp_path):
    """git log --since stops at an older-dated parent, so rescanning a day must cover the window and not miss a newer-dated commit behind it."""
    cache_root = tmp_path / "cache"; cache_root.mkdir()
    repo = mkrepo(tmp_path / "repo")
    _amend_base(repo, dt.datetime(2026, 12, 20, tzinfo=UTC).timestamp(), "repo-root")
    days = ["2026-12-20", "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-26"]
    commit_file(repo, "src/a.py", "keep\n", "day-25 commit", dt.datetime(2026, 12, 25, 8, 50, tzinfo=UTC).timestamp())
    pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], dt.datetime(2026, 12, 25, 12, tzinfo=UTC), days)

    commit_file(repo, "src/a.py", "older-dated parent\n", "older-dated parent", dt.datetime(2026, 12, 24, 3, 45, tzinfo=UTC).timestamp())
    pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], dt.datetime(2026, 12, 26, 0, tzinfo=UTC), days)
    commit_file(repo, "src/a.py", "keep\nfresh\n", "new day-25 commit", dt.datetime(2026, 12, 25, 4, 40, tzinfo=UTC).timestamp())

    after = dt.datetime(2026, 12, 26, 6, tzinfo=UTC)
    merged, good, _partial = pulse._ratio_git_counts(cache_root, [(repo, "repo-key")], after, days)
    fresh_root = tmp_path / "fresh"; fresh_root.mkdir()
    fresh_merged, fresh_good, _fresh_partial = pulse._ratio_git_counts(fresh_root, [(repo, "repo-key")], after, days)
    assert merged["2026-12-25"] == 2 and merged == fresh_merged and good == fresh_good
