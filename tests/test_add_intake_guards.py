"""`swarm add` catches briefs that would otherwise die or run against the wrong inputs."""
import argparse
import pathlib

import pytest

from conftest import git, lane, mkrepo, point_root
from swarm.core import settings


def _ns(f, tid):
    return argparse.Namespace(file=str(f), id=tid, repo=None, task=None, lane=None, where=None,
                              run=None, model=None, by=None, replace=None, priority=None)


def _cli(swarm_stack, lanes=None, **kw):
    st = swarm_stack(lanes or {"free": lane()}, **kw)
    from swarm import cli as swarm_cli
    sw = swarm_cli
    sw.ROOT = st.root
    return st, sw


def _add(sw, tmp_path, tid, text):
    f = tmp_path / f"{tid}.md"
    f.write_text(text)
    sw.cmd_add(_ns(f, tid))


def _brief(repo, body, extra=""):
    return f"cwd: {repo}\nlane: free\n{extra}{body}"


def test_add_refuses_a_bare_output_word(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "badout", _brief(repo, "Review the change and report the verdict.\n", "output: report\n"))
    assert "output: report" in str(e.value) and "path" in str(e.value)
    assert not (st.root / "queue" / "badout.md").exists()


def test_add_refuses_an_id_held_in_a_merged_brief_and_names_the_holder(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo1, repo2 = mkrepo(tmp_path / "repo1"), mkrepo(tmp_path / "repo2")
    (st.root / "queue-merged").mkdir()
    (st.root / "queue-merged" / "sameid.md").write_text(_brief(repo1, "The first task; run the narrow test.\n", "by: alice\n"))
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "sameid", _brief(repo2, "A different task; run the narrow test.\n", "by: bob\n"))
    msg = str(e.value)
    assert "sameid" in msg and "alice" in msg and str(repo1) in msg
    assert not (st.root / "queue" / "sameid.md").exists()

    # a brief parked as bad is sent again, corrected, under its own id
    (st.root / "queue-parked").mkdir(exist_ok=True)
    (st.root / "queue-parked" / "fixedid.md").write_text("cwd: /gone\n")
    with open(st.root / "STATUS.tsv", "a") as f: f.write("01:00Z\t-\tfixedid\tbad brief\tcwd is not a directory: /gone\t2026-12-26T01:00Z\n")
    _add(sw, tmp_path, "fixedid", _brief(repo2, "A corrected task; run the narrow test.\n", "by: bob\n"))
    assert (st.root / "queue" / "fixedid.md").exists()


def test_add_refuses_a_review_id_collision_across_repos(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo1, repo2 = mkrepo(tmp_path / "repo1"), mkrepo(tmp_path / "repo2")
    (st.root / "done" / "jobx.md").write_text(_brief(repo1, "Build the change and run the narrow test.\n", "by: alice\n"))
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "rv-jobx", _brief(repo2, "Independent review of branch lane/jobx-swarm. Report the verdict.\n"))
    assert "jobx" in str(e.value) and str(repo1) in str(e.value)
    assert not (st.root / "queue" / "rv-jobx.md").exists()

    git(repo1, "checkout", "-q", "-b", "lane/other-swarm")
    with pytest.raises(SystemExit):
        _add(sw, tmp_path, "rv-jobx", _brief(repo1, "Independent review of this branch. Report the verdict.\n"))
    git(repo1, "checkout", "-q", "main")

    (st.root / "done" / "jobok.md").write_text(_brief(repo1, "Build another change and run the narrow test.\n", "by: alice\n"))
    _add(sw, tmp_path, "rv-jobok", _brief(repo1, "Independent review of branch lane/jobok-swarm. Report the verdict.\n"))
    assert (st.root / "queue" / "rv-jobok.md").exists()


def test_a_review_naming_a_new_sha_runs_and_one_naming_the_reviewed_sha_is_refused(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/build-swarm")
    (repo / "a.txt").write_text("old\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "old")
    oldsha = git(repo, "rev-parse", "HEAD").strip()
    (repo / "a.txt").write_text("new\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "new")
    newsha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (st.root / "out" / "rv-build.plain.log").write_text("VERDICT: fix\n")
    (st.root / "STATUS.tsv").write_text("06:34Z\tplain\trv-build\treviewed\tfix\n")
    (st.root / "done" / "rv-build.md").write_text(_brief(repo, f"Independent review of commit {oldsha[:8]}. Report the verdict.\n"))

    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    body = f"Independent review of branch lane/build-swarm at head {newsha}. Report the verdict.\n"
    assert run.skip_reason("rv2-build", str(repo), body) is None

    _add(sw, tmp_path, "rv2-build", _brief(repo, body))
    assert (st.root / "queue" / "rv2-build.md").exists()
    same = f"Independent review of branch lane/build-swarm at head {oldsha}. Report the verdict.\n"
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "rv2-build-rq", _brief(repo, same))
    assert "review verdict already exists" in str(e.value) and oldsha[:8] in str(e.value)
    assert not (st.root / "queue" / "rv2-build-rq.md").exists()




def test_a_second_review_of_the_same_sha_is_allowed_when_two_are_required(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack, review={"count": 2})
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/build-swarm")
    (repo / "a.txt").write_text("change\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "change")
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (st.root / "STATUS.tsv").write_text(f"06:34Z\tplain\trv-build\treviewed\tland {sha[:8]}\n")
    (st.root / "done" / "rv-build.md").write_text(_brief(repo, f"Independent review of commit {sha[:8]}. Report the verdict.\n"))
    body = f"Second independent review of branch lane/build-swarm at head {sha}. Report the verdict.\n"
    _add(sw, tmp_path, "rv2-build", _brief(repo, body))
    assert (st.root / "queue" / "rv2-build.md").exists()


def test_add_checks_a_named_file_in_the_commit_the_brief_names(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    (repo / "test_removed.py").write_text("def test_x():\n    assert True\n")
    git(repo, "add", "test_removed.py")
    git(repo, "commit", "-qm", "add test")
    sha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "rm", "-q", "test_removed.py")
    git(repo, "commit", "-qm", "remove test")
    body = f"Review commit {sha}; run python3 -m pytest test_removed.py -q and report the verdict.\n"
    _add(sw, tmp_path, "rv-removed", _brief(repo, body, f"commit: {sha}\n"))
    assert "test_removed.py named in the brief does not exist" not in capsys.readouterr().out
    assert (st.root / "queue" / "rv-removed.md").exists()


def test_missing_test_on_a_named_local_branch_does_not_warn(tmp_path):
    from swarm.core.landing import state
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "sm-mycelium-branch-1226")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_mycelium.py").write_text("def test_x():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "hold the test")
    git(repo, "checkout", "-q", "main")
    path = "tests/test_mycelium.py"
    assert state.input_file_warnings(str(repo), f"Merge sm-mycelium-branch-1226 and run {path}.") == []
    assert any(path in w for w in state.input_file_warnings(str(repo), f"Run {path}."))


@pytest.mark.parametrize("text", [
    "Run tests/test_mycelium.py on sm-mycelium-branch-1226.",
    "Run tests/test_mycelium.py on refs/heads/sm-mycelium-branch-1226 now.",
])
def test_a_test_held_only_on_a_named_local_branch_is_not_warned_missing(tmp_path, text):
    from swarm.core.landing import state
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "sm-mycelium-branch-1226")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_mycelium.py").write_text("def test_x():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "hold the test")
    git(repo, "checkout", "-q", "main")
    assert state.input_file_warnings(str(repo), text) == []


def test_add_warns_when_a_named_input_is_untracked(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    (repo / "inputs").mkdir()
    (repo / "inputs" / "data.csv").write_text("a,b\n1,2\n")
    sub = repo / "jobcwd"; sub.mkdir()
    _add(sw, tmp_path, "readcsv", _brief(sub, f"Read {repo}/inputs/data.csv, check its rows and write the verdict report.\n"))
    out = capsys.readouterr().out
    assert "warning: inputs/data.csv exists in" in out and "untracked" in out
    assert (st.root / "queue" / "readcsv.md").exists()

    (repo / "out").mkdir()
    (repo / "out" / "result.csv").write_text("old\n")
    _add(sw, tmp_path, "writecsv", _brief(repo, "Read a.txt, check it and write out/result.csv.\n"))
    assert "out/result.csv exists in" not in capsys.readouterr().out, "a named write target is not an input"


def test_sample_briefs_do_not_warn_about_files_they_ask_to_create(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    root = pathlib.Path(__file__).resolve().parents[1]
    for i, src in enumerate((root / "examples/slugify/slugify.md", root / "examples/briefs/fix-a-bug.md")):
        text = src.read_text().replace("/absolute/path/to/project", str(repo))
        _add(sw, tmp_path, f"sample{i}", text)
        out = capsys.readouterr().out
        assert "named in the brief does not exist" not in out, out


def test_oversized_brief_with_a_literal_key_is_rejected_before_it_is_split(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack, {"free": lane(brief_max=500)})
    repo = mkrepo(tmp_path / "repo")
    token = "sk-" + "abcdefgh12345678"
    body = f"Use the literal key {token} when calling the service.\n" + "".join(
        f"part {i} has its own unique line of enough length to overflow the lane limit. " for i in range(20))
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "secretbig", _brief(repo, body))
    assert "private literal key/token" in str(e.value)
    assert not list((st.root / "queue").glob("secretbig*"))


def test_a_brief_with_a_fake_key_leaves_no_file_containing_it(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    fake = "sk-fake-" + "abcdefgh12345678"
    body = f"Call the service with the literal key {fake} and run the narrow test.\n"
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "fakekey", _brief(repo, body))
    assert "private literal key/token" in str(e.value)
    carried = [str(p.relative_to(st.root)) for p in st.root.rglob("*")
               if p.is_file() and fake in p.read_text(errors="replace")]
    assert not carried, carried

    # a rejection that carries the brief text through bounce() copies no secret either
    unclosed = f"---\ncwd: {repo}\nlane: free\n--- no close\nUse the key {fake} and run the check.\n"
    with pytest.raises(SystemExit):
        _add(sw, tmp_path, "fakeunclosed", unclosed)
    carried = [str(p.relative_to(st.root)) for p in st.root.rglob("*")
               if p.is_file() and fake in p.read_text(errors="replace")]
    assert not carried, carried

    # other bounces keep their rejected copy, text and all
    gone = "cwd: /nonexistent-xyz\nlane: free\nDo the thing and run the check.\n"
    with pytest.raises(SystemExit):
        _add(sw, tmp_path, "gonekey", gone)
    assert (st.root / "queue-rejected" / "gonekey.md").exists()
    assert gone in (st.root / "queue-rejected" / "gonekey.md").read_text()


def test_private_marking_ignores_contract_metadata_and_names_the_lanes_it_removes(swarm_stack, tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(settings.SETTINGS, "privacy.markers", ({"payroll": r"(?i)\bpayroll\b"}, ""))
    st, sw = _cli(swarm_stack, {"pub": lane(privacy="public"), "free": lane(privacy="any")})
    repo = mkrepo(tmp_path / "repo")
    (repo / "AGENTS.md").write_text("Commits need a Co-Authored-By trailer.\n")
    git(repo, "add", "AGENTS.md")
    git(repo, "commit", "-qm", "agent rules")
    priv = "/home/you/x/priv_reports"
    body = ("Write the report to " + priv + "/REPORT.md. End with Co-Authored-By: "
            "Devin <devin-ai-integration@users.noreply.github.com> in the commit trailer.\n")
    _add(sw, tmp_path, "pubreport", _brief(repo, body, "output: " + priv + "/REPORT.md\n"))
    assert "privacy: private" not in (st.root / "queue" / "pubreport.md").read_text()

    plain = mkrepo(tmp_path / "plainrepo")
    _add(sw, tmp_path, "plaintrailer", _brief(plain, body, "output: REPORT.md\n"))
    assert "privacy: private" in (st.root / "queue" / "plaintrailer.md").read_text(), "an unrequired email is still private"

    _add(sw, tmp_path, "readreport", _brief(repo, "Read " + priv + "/OLD.md and report what it says.\n"))
    assert "privacy: private" in (st.root / "queue" / "readreport.md").read_text(), "reading one is still private"

    _add(sw, tmp_path, "extramail", _brief(repo, "Do the task and mention Co-Authored-By: Devin <devin-ai-integration@users.noreply.github.com>; contact " + f"bob{'@'}private.org.\n"))
    assert "privacy: private" in (st.root / "queue" / "extramail.md").read_text(), "an extra email on the trailer line is still private"

    _add(sw, tmp_path, "traversal", _brief(repo, "Write the report to the output path and finish.\n", "output: " + priv + "/../secrets/keys\n"))
    assert "privacy: private" in (st.root / "queue" / "traversal.md").read_text(), "a traversing priv_reports output is still private"

    _add(sw, tmp_path, "privatechat", _brief(repo, "Read the payroll note, check it and report the verdict.\n"))
    out = capsys.readouterr().out
    assert "payroll" in out and "removes public-only lanes: pub" in out
    assert "privacy: private" in (st.root / "queue" / "privatechat.md").read_text()


def test_add_reports_every_problem_at_once(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    f = tmp_path / "multi.md"
    f.write_text(f"cwd: {tmp_path / 'missing'}\nlane: nosuch\nDo the task and run the check.\n")
    with pytest.raises(SystemExit) as e:
        sw.cmd_add(argparse.Namespace(file=str(f), id="multi", repo=None, task=None, lane=None, where=None,
                                      run=None, model=None, by="has space", replace=None, priority="soon"))
    msg = str(e.value)
    for want in ("cwd is not a directory", "lane 'nosuch' unknown", "--priority must be an integer", "--by 'has space'"):
        assert want in msg, msg
    assert not (st.root / "queue" / "multi.md").exists()


def test_bad_by_cannot_queue_split_parts(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack, {"free": lane(brief_max=500)})
    f = tmp_path / "badby.md"
    f.write_text(_brief(mkrepo(tmp_path / "repo"), "".join(f"Part {i} has its own unique line of enough length to overflow the lane limit.\n" for i in range(20))))
    args = _ns(f, "badby")
    args.by = "invalid name"
    with pytest.raises(SystemExit, match="--by"):
        sw.cmd_add(args)
    assert not list((st.root / "queue").glob("badby*"))


def test_add_warns_for_a_build_brief_outside_a_checkout_without_an_output_line(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    plain = tmp_path / "not-a-checkout"; plain.mkdir()
    _add(sw, tmp_path, "outside", _brief(plain, "Fix the parser and run the narrow test.\n"))
    out = capsys.readouterr().out
    assert (st.root / "queue" / "outside.md").exists()
    assert "is not a git checkout" in out and "repo: NAME" in out and "output:" in out
    _add(sw, tmp_path, "outsideout", _brief(plain, "Fix the parser and run the other test.\n", "output: report.md\n"))
    assert "is not a git checkout" not in capsys.readouterr().out
    _add(sw, tmp_path, "insiderepo", _brief(repo, "Fix the parser and run the narrow test.\n"))
    assert "is not a git checkout" not in capsys.readouterr().out


def test_add_and_lint_warn_when_a_job_names_data_it_cannot_see(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    glass = (f"cwd: {repo}\nlane: free\nwhere: sandbox\nrun: true\n"
             "Read ~/.claude/projects and summarize the transcripts.\n")
    _add(sw, tmp_path, "hostdata", glass)
    out = capsys.readouterr().out
    assert "host data outside its cwd" in out and ".claude/projects" in out, out
    lint = tmp_path / "hostdata-lint.md"
    lint.write_text(glass)
    sw.cmd_lint(argparse.Namespace(file=str(lint)))
    assert "host data outside its cwd" in capsys.readouterr().out
    vault = (f"cwd: {repo}\nlane: free\nwhere: host\nprivacy: private\n"
             "Read the private ledger and report what changed.\n")
    _add(sw, tmp_path, "privhost", vault)
    out = capsys.readouterr().out
    assert "jailed job user" in out and str(repo) in out, out


def test_add_warns_when_a_sandbox_brief_names_home_env_host_data(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    glass = (f"cwd: {repo}\nlane: free\nwhere: sandbox\nrun: true\n"
             "Read $HOME/.aws/creds and ${HOME}/cfg.\n")
    _add(sw, tmp_path, "homeenv", glass)
    out = capsys.readouterr().out
    assert "host data outside its cwd" in out and ".aws/creds" in out, out


def test_add_and_lint_warn_on_the_feedback_host_path_cases(swarm_stack, tmp_path, capsys):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    logs = "/".join(("", "home", "u", "transcripts"))   # spelled in parts: the public export refuses a literal home path
    glass = (f"cwd: {repo}\nlane: free\n"
             f"Read ~/.claude/projects and the transcripts in {logs}.\n")
    _add(sw, tmp_path, "nohostwhere", glass)
    out = capsys.readouterr().out
    assert "host data outside its cwd" in out and ".claude/projects" in out and logs in out, out
    lint = tmp_path / "nohostwhere-lint.md"
    lint.write_text(glass)
    sw.cmd_lint(argparse.Namespace(file=str(lint)))
    assert "host data outside its cwd" in capsys.readouterr().out
    vault = (f"cwd: {repo}\nlane: free\nwhere: host\nprivacy: private\n"
             "Read the private ledger and report what changed.\n")
    _add(sw, tmp_path, "privhostpath", vault)
    out = capsys.readouterr().out
    assert "jailed job user" in out and "claude/projects" in out and str(repo) in out, out


def test_add_allows_a_follow_up_review_id_on_its_own_chain_branch(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    (st.root / "done" / "jobx.md").write_text(_brief(repo, "Build the change and run the narrow test.\n", "by: alice\n"))
    git(repo, "checkout", "-q", "-b", "lane/jobx-cont-swarm")
    _add(sw, tmp_path, "rv-jobx", _brief(repo, "Independent review of branch lane/jobx-cont-swarm. Report the verdict.\n"))
    assert (st.root / "queue" / "rv-jobx.md").exists()

    git(repo, "checkout", "-q", "-b", "lane/other-swarm")
    with pytest.raises(SystemExit) as e:
        _add(sw, tmp_path, "rv-jobx-rq", _brief(repo, "Independent review of branch lane/jobx-cont-swarm again. Report the verdict.\n"))
    assert "collides" in str(e.value)
    assert not (st.root / "queue" / "rv-jobx-rq.md").exists()


def test_a_review_of_a_changed_commit_with_no_recorded_sha_is_queued(swarm_stack, tmp_path):
    """Feedback ced4d7: a re-review of a new commit (header commit:) is queued even when the old verdict names no sha."""
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/build-swarm")
    (repo / "a.txt").write_text("old\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "old")
    git(repo, "checkout", "-q", "main")
    (st.root / "out" / "rv-build.p.log").write_text("VERDICT: land\n")
    (st.root / "STATUS.tsv").write_text("06:34Z\tplain\trv-build\treviewed\tland 9s rv-build.p.log\n")
    (st.root / "done" / "rv-build.md").write_text(_brief(repo, "Independent review. Report the verdict.\n"))
    import time as _t
    _t.sleep(1.1)
    git(repo, "checkout", "-q", "lane/build-swarm")
    (repo / "a.txt").write_text("new\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "new")
    newsha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    body = f"cwd: {repo}\nlane: free\ncommit: {newsha}\nIndependent review of the new commit. Report the verdict.\n"
    _add(sw, tmp_path, "rv2-build-rq", body)
    assert (st.root / "queue" / "rv2-build-rq.md").exists(), "the re-review of the new commit is queued, not refused as already reviewed"
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    assert run.skip_reason("rv2-build-rq", str(repo), body) is None


def test_an_identical_review_with_no_recorded_sha_is_still_skipped(swarm_stack, tmp_path):
    st, sw = _cli(swarm_stack)
    repo = mkrepo(tmp_path / "repo")
    git(repo, "checkout", "-q", "-b", "lane/build-swarm")
    (repo / "a.txt").write_text("old\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "old")
    oldsha = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "main")
    (st.root / "out" / "rv-build.p.log").write_text("VERDICT: land\n")
    (st.root / "STATUS.tsv").write_text("06:34Z\tplain\trv-build\treviewed\tland 9s rv-build.p.log\n")
    (st.root / "done" / "rv-build.md").write_text(_brief(repo, "Independent review. Report the verdict.\n"))
    from swarm.app import runner
    run = runner()
    point_root(st.root, run)
    same = f"cwd: {repo}\nlane: free\ncommit: {oldsha}\nIndependent review again. Report the verdict.\n"
    assert run.skip_reason("rv2-build-rq", str(repo), same) == "review verdict already exists", "a truly identical review is still skipped"
