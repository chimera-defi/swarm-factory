"""Review rv-973-askpin-1229 cases: a no-git folder job whose output lands under the system temp directory stays on the host, and a file passed as --input=data.csv reaches the box."""
import pathlib, subprocess

import pytest


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; r_dir = home / "repo"; r_dir.mkdir(parents=True); monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({})
    run_mod = st.load("run")
    git(r_dir, "init", "-q", "-b", "main"); (r_dir / "f").write_text("x"); git(r_dir, "add", "f"); git(r_dir, "commit", "-qm", "i")
    git(r_dir, "checkout", "-qb", "wt/fix-1"); (r_dir / "f").write_text("y"); git(r_dir, "commit", "-qam", "fix"); git(r_dir, "checkout", "-q", "main")
    (home / "notes.md").write_text("plain"); (home / "secrets").mkdir(); (home / "secrets" / "k.md").write_text("s")
    return r_dir, run_mod


def test_a_temp_dir_output_of_a_no_git_folder_job_stays_on_the_host(repo, tmp_path):
    repo_dir, run = repo
    work = tmp_path / "nogit"; work.mkdir()
    (work / "data.csv").write_text("a,b\n1,2\n")
    body = "Summarize data.csv and write the report to /tmp/swarm-ask-x/out.md.\n"
    r = run.host_only_reason("ask-tmpout", {}, str(work), body)
    assert r and r["kind"] == "writes a host path", r
    body_ro = "Summarize data.csv; /tmp/swarm-ask-x/out.md is read-only input.\n"
    assert run.host_only_reason("ask-tmpout-ro", {}, str(work), body_ro) is None, "a temp path nobody writes does not pin"


def test_a_file_passed_after_equals_reaches_the_box(repo, tmp_path):
    repo_dir, run = repo
    work = tmp_path / "nogit2"; work.mkdir()
    (work / "data.csv").write_text("a,b\n1,2\n")
    body = "Run --input=data.csv and report.\n"
    assert run.host_only_reason("ask-eq", {}, str(work), body) is None, "only-reads file after = is box-safe"
    files = run.done_reports_named(body, cwd=str(work))
    assert files and pathlib.Path(files[0]).name == "data.csv", files
    shown = run.box_brief(body, files, cwd=str(work))
    assert "--input=/tmp/swarm-reports" in shown and shown.split("--input=")[1].split()[0].endswith("data.csv"), shown
    (work / "key.txt").write_text('api_key = "|abcdef123456"\n'.replace("|", ""))
    r = run.host_only_reason("ask-eq-secret", {}, str(work), "Run --input=key.txt and report.\n")
    assert r and r["kind"] == "brief names a live file", r
