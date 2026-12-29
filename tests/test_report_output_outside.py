"""A report job whose output: file is written outside the repo is ok when the file exists and is new; without it, no-change."""
import time
from conftest import git, lane, mkrepo, point_root


def _task(out, start):
    return {"id": "rep-outside-1", "cwd": "/w/repo", "brief": "Reconcile the rows and write the report.\n",
            "opts": {"output": str(out)}, "t_start": start}


def test_output_written_after_job_start_is_not_noop(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    out = tmp_path / "priv_reports" / "X.md"
    out.parent.mkdir()
    start = time.time() - 10
    out.write_text("report\n")
    task = _task(out, start)
    assert run.named_output(task) is True
    assert run.noop_task(task) is False
    assert run.build_noop(task, "no-change", "x") is False
    assert run.no_work_brief(task, "no-change") is False
    assert run.output_gate(task, "ok") is None


def test_output_missing_stays_no_change(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    out = tmp_path / "priv_reports" / "missing.md"
    task = _task(out, time.time() - 10)
    assert run.named_output(task) is False
    assert run.noop_task(task) is True
    assert run.build_noop(task, "no-change", "x") is True
    assert run.no_work_brief(task, "no-change") is True


def test_prose_named_report_file_must_exist_after_ok(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = tmp_path / "repo"; repo.mkdir()
    task = {"id": "rep-prose-1", "cwd": str(repo), "brief": "Write the reconciliation.\nREPORT: notes/out.md\n", "opts": {}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") == "fail missing_output"
    (repo / "notes").mkdir(); (repo / "notes" / "out.md").write_text("done\n")
    assert run.output_gate(task, "ok") is None


def test_indented_example_log_report_line_is_not_a_brief_contract(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    brief = ("Fix repeated failure cause.\n3 newest example brief ids with the last 15 log lines of each:\n"
             "  Report: `research/comeback/forward_tickers.md`\n  Verdict: done\n"
             "find the root cause, fix it in code with one test\n")
    assert run.telemetry.report_name(brief) is None
    repo = tmp_path / "repo"; repo.mkdir()
    task = {"id": "rep-example-1", "cwd": str(repo), "brief": brief, "opts": {}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") is None
    assert run.telemetry.report_name("Write the reconciliation.\nREPORT: notes/out.md\n") == "notes/out.md"
    assert run.telemetry.report_name("Read `git show lane/x-report:reports/X.md` first.") is None   # a git ref:path, not a report line


def test_a_boxed_scan_output_lands_at_its_named_path_and_satisfies_output_gate(swarm_stack, tmp_path, monkeypatch):
    import io, tarfile
    from swarm.boxes import outputs
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    home = tmp_path / "home"; home.mkdir(); monkeypatch.setenv("HOME", str(home))
    work = home / ".sessions" / "scan" / "work"; work.mkdir(parents=True)
    out = work / "out" / "x.tsv"
    task = {"id": "rfd-agentref-out", "cwd": str(work), "brief": f"Write {out}\n", "opts": {"output": str(out)}, "t_start": __import__("time").time() - 1}
    writes = run.write_targets(task)
    assert writes == {str(out.resolve()): str(out.resolve().relative_to(home.resolve()))}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        rel = next(iter(writes.values())); data = b"row\t1\n"
        info = tarfile.TarInfo(rel); info.size = len(data); tf.addfile(info, io.BytesIO(data))
    outputs.land_writes("free", task, buf.getvalue(), writes, run.write_ok, lambda *a: None)
    assert out.read_text() == "row\t1\n"
    assert run.named_output(task) is True
    assert run.output_gate(task, "ok") is None


def test_a_report_committed_under_the_jobs_work_folder_counts_as_its_output(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    wt = repo / "work" / "j1"
    git(repo, "worktree", "add", "-q", "-b", "lane/j1-swarm", str(wt))
    start = git(wt, "rev-parse", "HEAD").strip()
    nested = wt / "work" / "j1" / "reports"
    nested.mkdir(parents=True)
    (nested / "ASK1.md").write_text("report\n")
    git(wt, "add", "-f", "work/j1/reports/ASK1.md")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "report")
    task = {"id": "j1", "cwd": str(repo), "tree": (str(repo), str(wt), "lane/j1-swarm", start),
            "opts": {"output": "reports/ASK1.md", "check": "test -s reports/ASK1.md"}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") is None
    assert (wt / "reports" / "ASK1.md").read_text() == "report\n"


def test_the_canonical_reports_copy_wins_over_a_nested_work_copy(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    wt = repo / "work" / "j1"
    git(repo, "worktree", "add", "-q", "-b", "lane/j1-swarm", str(wt))
    start = git(wt, "rev-parse", "HEAD").strip()
    (wt / "work" / "j1" / "reports").mkdir(parents=True)
    (wt / "reports").mkdir()
    (wt / "reports" / "ASK1.md").write_text("canonical\n")
    (wt / "work" / "j1" / "reports" / "ASK1.md").write_text("nested\n")
    git(wt, "add", "-f", "reports/ASK1.md", "work/j1/reports/ASK1.md")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "reports")
    out = tmp_path / "out" / "ASK1.md"
    task = {"id": "j1", "cwd": str(repo), "tree": (str(repo), str(wt), "lane/j1-swarm", start),
            "opts": {"output": str(out)}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") is None
    assert out.read_text() == "canonical\n"


def test_brief_that_writes_a_named_file_outside_the_checkout_counts_as_output(swarm_stack, tmp_path):
    """A read-only brief that says 'Write ... to /abs/file.jsonl' is ok when that file was freshly written, not no_work."""
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    out = tmp_path / "outside-reads" / "reads" / "batch_006.jsonl"
    out.parent.mkdir(parents=True)
    start = time.time() - 10
    out.write_text('{"path": "x"}\n')
    brief = f"Read-only job. Change no repo file; no commit.\nWrite one JSON line per block to {out}.\n"
    task = {"id": "oddlot-r2-006-1229-retry", "cwd": "/w/repo", "brief": brief, "opts": {}, "t_start": start}
    assert run.named_output(task) is True
    assert run.noop_task(task) is False
    assert run.no_work_brief(task, "no-change") is False
    assert run.build_noop(task, "no-change", "x") is False


def test_a_stale_named_file_outside_the_checkout_stays_no_work(swarm_stack, tmp_path):
    import os
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    out = tmp_path / "outside-reads" / "reads" / "batch_006.jsonl"
    out.parent.mkdir(parents=True)
    out.write_text('{"path": "old"}\n')
    start = time.time()
    os.utime(out, (start - 3600, start - 3600))
    brief = f"Read-only job. Change no repo file; no commit.\nWrite one JSON line per block to {out}.\n"
    task = {"id": "oddlot-r2-006-1229-retry", "cwd": "/w/repo", "brief": brief, "opts": {}, "t_start": start}
    assert run.named_output(task) is False
    assert run.no_work_brief(task, "no-change") is True
    assert run.build_noop(task, "no-change", "x") is True


def test_a_report_committed_directly_under_the_jobs_work_folder_counts_as_its_output(swarm_stack, tmp_path):
    """A read-only reviewer writes work/<id>/<id>.md (no reports/ subdir) for an output: path outside the repo."""
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    wt = repo / "work" / "j1"
    git(repo, "worktree", "add", "-q", "-b", "lane/j1-swarm", str(wt))
    start = git(wt, "rev-parse", "HEAD").strip()
    (wt / "work" / "j1").mkdir(parents=True)
    (wt / "work" / "j1" / "sweep-verify-1229.md").write_text("report\n")
    git(wt, "add", "-f", "work/j1/sweep-verify-1229.md")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "report")
    out = tmp_path / "owner" / "sweep-verify-1229.md"
    task = {"id": "j1", "cwd": str(repo), "tree": (str(repo), str(wt), "lane/j1-swarm", start),
            "opts": {"output": str(out)}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") is None
    assert out.read_text() == "report\n"
