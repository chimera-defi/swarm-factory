import datetime as dt
import os
import shutil
import pytest

from conftest import commit, git, lane, mkrepo


def test_a_job_whose_worktree_was_removed_is_checked_in_the_repo_that_holds_its_commit(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"   # repos under the swarm root are review clones, so the test repo sits beside it
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    shas = {}
    for job in ("merged", "waiting"):
        wt = tmp_path / ("wt-" + job)
        git(repo, "worktree", "add", "-q", "-b", f"lane/{job}-swarm", str(wt))
        commit(wt, job, now.timestamp() - 8 * 3600)
        shas[job] = git(wt, "rev-parse", "HEAD")
        shas[job] = getattr(shas[job], "stdout", shas[job]).strip()
    git(repo, "merge", "-q", "--no-ff", "-m", "land", "lane/merged-swarm")
    shas["gone"] = "0" * 39 + "1"   # a commit no local repo holds
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "seed.md").write_text(f"cwd: {repo}\n")   # any brief that names the main checkout
    for job in shas:
        (root / "done" / f"{job}.md").write_text(f"cwd: {tmp_path / ('wt-' + job)}\n")
    for job in ("merged", "waiting"):
        git(repo, "worktree", "remove", "--force", str(tmp_path / ("wt-" + job)))
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 1), got
    assert pulse.done_unlanded_line(got).endswith(": 1 (1 not checked: no brief, repo or commit found here)")


@pytest.mark.parametrize("digits", [40, 10])
def test_a_job_whose_newest_review_of_its_commit_is_drop_is_not_counted(swarm_stack, tmp_path, monkeypatch, digits):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    shas = {}
    for job in ("dropped", "revived"):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = commit(repo, job, now.timestamp() - 8 * 3600)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir(); (root / "out").mkdir()
    for job in shas:
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\n")
    def review(rid, job, verdict, age):
        (root / "done" / f"{rid}.md").write_text(f"cwd: {repo}\nlane: any\ncommit: {shas[job][:digits]}\nReview.\n")
        p = root / "out" / f"{rid}.x.log"
        p.write_text(f"VERDICT: {verdict}\n")
        os.utime(p, (now.timestamp() - age, now.timestamp() - age))
    review("rv-dropped", "dropped", "drop", 10)
    review("rv-revived", "revived", "drop", 20)
    review("rv2-revived", "revived", "land", 10)
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"], got["landed"]) == (1, 0, []), got

def test_a_review_owner_job_is_not_counted_as_unlanded(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401  (wires the report add-ons)
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir(exist_ok=True)
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    git(repo, "checkout", "-q", "-b", "lane/owned-swarm", "main")
    sha = commit(repo, "owned", now.timestamp() - 8 * 3600)
    git(repo, "checkout", "-q", "main")
    (root / "done").mkdir(exist_ok=True)
    (root / "done" / "owned.md").write_text(f"cwd: {repo}\nreview: owner\nDo the work.\n")
    con = T.connect()
    con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)",
                ("owned", sha, pulse.iso_minute(now - dt.timedelta(hours=8))))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (0, 0), got


def _commit_files(repo, files, msg, when):
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        git(repo, "add", rel)
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    git(repo, "commit", "-qm", msg, env=e)
    return git(repo, "rev-parse", "HEAD").strip()


def test_report_only_branches_are_not_counted_as_unlanded(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    shas = {}
    for job, rel in (("rep-reports", "reports/NOTES.md"), ("rep-audit", "AUDIT-1226.md"),
                     ("rep-audit2", "X_AUDIT_2.md"), ("rep-report", "REPORT_1226.md")):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = _commit_files(repo, {rel: "report\n"}, job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    for job in shas:
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo the work.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"], got["landed"]) == (0, 0, []), got


def test_report_only_brief_committing_a_root_report_is_not_counted_but_a_docs_build_is(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    shas = {}
    for job, rel in (("chk", "ASKS_731_WRAPPED_LABEL.md"), ("doc", "docs/guide.md")):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = _commit_files(repo, {rel: "text\n"}, job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    (root / "done" / "chk.md").write_text(f"cwd: {repo}\nWrite nothing into the repo; a check only.\n")
    (root / "done" / "doc.md").write_text(f"cwd: {repo}\nDocument the flag, no code change.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0), got


def test_work_already_on_main_under_another_sha_is_not_counted(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, other, now = mkrepo(tmp_path / "repo"), mkrepo(tmp_path / "notes-repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    git(other, "branch", "-m", "main", "master")
    shas = {}
    for job, rel in (("copy", "b.txt"), ("rebased", "c.txt"), ("trap", "d.txt")):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = _commit_files(repo, {rel: job + "\n"}, job, when)
        git(repo, "checkout", "-q", "main")
    for job in ("copy", "rebased"):
        git(repo, "cherry-pick", shas[job])
    git(repo, "cherry-pick", "--no-commit", shas["trap"])
    (repo / "d.txt").write_text("not the same work\n")
    git(repo, "add", "d.txt")
    e = {"GIT_AUTHOR_DATE": f"@{int(when + 1)} +0000", "GIT_COMMITTER_DATE": f"@{int(when + 1)} +0000"}
    git(repo, "commit", "-qm", "trap", env=e)
    git(other, "checkout", "-q", "-b", "lane/card-swarm", "master")
    shas["card"] = _commit_files(other, {"e.txt": "card\n"}, "card", when)
    git(other, "checkout", "-q", "master")
    git(other, "cherry-pick", shas["card"])
    (root / "done").mkdir()
    for job in shas:
        cwd = other if job == "card" else repo
        (root / "done" / f"{job}.md").write_text(f"cwd: {cwd}\nDo the work.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (1, 0), got
    assert {f"copy {shas['copy']}", f"rebased {shas['rebased']}", f"card {shas['card']}"} <= set(got["landed"])
    assert f"trap {shas['trap']}" not in got["landed"]


def test_unmerged_code_in_a_second_repo_stays_counted(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo-b"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    shas = {}
    for job, rel in (("merged-sw-repo-b-2551a4", "x.py"), ("xask-888-build", "y.py")):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = _commit_files(repo, {rel: job + "\n"}, job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    for job in shas:
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo the work.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (2, 0), got


def test_requested_report_deliverables_are_still_not_counted(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    jobs = {
        "m1-numcheck": "reports/NUMCHECK_M1.md",
        "audio-rest-1225": "reports/AUDIO_QA_REST_1225.md",
        "st-csv-sources-1226-retry": "reports/ST_CSV_SOURCES_1226.md",
    }
    shas = {}
    for job, rel in jobs.items():
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        shas[job] = _commit_files(repo, {rel: "report\n"}, job, when)
        git(repo, "checkout", "-q", "main")
    (root / "done").mkdir()
    for job, rel in jobs.items():
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nreport: {rel}\nDeliver the report.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"], got["landed"]) == (0, 0, []), got


def _pick_with_edit(repo, sha, rel, text, msg, when):
    git(repo, "cherry-pick", "--no-commit", sha)
    (repo / rel).write_text(text)
    git(repo, "add", rel)
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    git(repo, "commit", "-qm", msg, env=e)


def test_cherry_picks_with_conflict_edits_match_subject_and_author_time_for_every_commit(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    shas, picked = {}, {}
    git(repo, "checkout", "-q", "-b", "lane/picked-swarm", "main")
    picked["p1"] = _commit_files(repo, {"p1.txt": "one\n"}, "picked one", when)
    picked["p2"] = _commit_files(repo, {"p2.txt": "two\n"}, "picked two", when + 1)
    shas["picked"] = picked["p2"]
    git(repo, "checkout", "-q", "-b", "lane/partial-swarm", "main")
    shas["partial"] = _commit_files(repo, {"q1.txt": "one\n"}, "partial one", when)
    shas["partial2"] = _commit_files(repo, {"q2.txt": "two\n"}, "partial two", when + 1)
    git(repo, "checkout", "-q", "-b", "lane/subjectonly-swarm", "main")
    shas["subjectonly"] = _commit_files(repo, {"s1.txt": "one\n"}, "same subject", when)
    git(repo, "checkout", "-q", "main")
    _pick_with_edit(repo, picked["p1"], "p1.txt", "one changed\n", "picked one", when)
    _pick_with_edit(repo, picked["p2"], "p2.txt", "two changed\n", "picked two", when + 1)
    _pick_with_edit(repo, shas["partial2"], "q2.txt", "two changed\n", "partial two", when + 1)
    _pick_with_edit(repo, shas["subjectonly"], "s1.txt", "one changed\n", "same subject", when + 5)
    (root / "done").mkdir()
    for job in ("picked", "partial", "subjectonly"):
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo the work.\n")
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in (("picked", shas["picked"]), ("partial", shas["partial2"]), ("subjectonly", shas["subjectonly"])):
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    got = pulse.done_unlanded(root, now)
    assert (got["n"], got["unread"]) == (2, 0), got
    assert f"picked {shas['picked']}" in got["landed"]
    assert f"partial {shas['partial2']}" not in got["landed"]
    assert f"subjectonly {shas['subjectonly']}" not in got["landed"]


def test_a_land_verdict_for_an_older_branch_tip_is_stale_not_verdict_land(swarm_stack, tmp_path, monkeypatch):
    swarm_stack({"a": lane()})
    from swarm import ops_loop  # noqa: F401
    from swarm.core import telemetry as T
    from swarm.addons import pulse, reports as rep
    root = tmp_path / "swarm"; root.mkdir()
    monkeypatch.setattr(T, "ROOT", root)
    monkeypatch.setitem(rep.PULSE, "ROOT", root)
    monkeypatch.setattr(pulse, "PULSE", rep.PULSE)
    repo, now = mkrepo(tmp_path / "repo"), dt.datetime.now(dt.timezone.utc)
    when = now.timestamp() - 8 * 3600
    (root / "done").mkdir(); (root / "out").mkdir()
    shas = {}
    for job in ("stale", "fresh"):
        git(repo, "checkout", "-q", "-b", f"lane/{job}-swarm", "main")
        old = _commit_files(repo, {f"{job}.txt": "one\n"}, "first", when)
        if job == "stale":
            shas[job] = _commit_files(repo, {"stale2.txt": "two\n"}, "second", when + 60)
        else:
            shas[job] = old
        git(repo, "checkout", "-q", "main")
        (root / "done" / f"{job}.md").write_text(f"cwd: {repo}\nDo the work.\n")
        (root / "done" / f"rv-{job}.md").write_text(f"cwd: {repo}\nlane: any\ncommit: {old}\nReview.\n")
        p = root / "out" / f"rv-{job}.x.log"
        p.write_text("VERDICT: land\n")
        os.utime(p, (when, when))
    con = T.connect()
    ended = pulse.iso_minute(now - dt.timedelta(hours=8))
    for job, sha in shas.items():
        con.execute("INSERT INTO jobs (job, lane, brief_type, ok, head_sha, base_sha, ended) VALUES (?, 'a', 'build', 1, ?, '', ?)", (job, sha, ended))
    con.commit(); con.close()
    from swarm.addons import unlanded as U
    rows = {r["id"]: r for r in U.unlanded_rows(root, now)}
    assert rows["stale"]["verdict"] == "stale" and rows["stale"]["reason"] == "stale review verdict", rows["stale"]
    assert rows["fresh"]["verdict"] == "land" and rows["fresh"]["reason"] == "verdict land, not merged", rows["fresh"]
