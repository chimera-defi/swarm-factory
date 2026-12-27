"""A report job whose output: file is written outside the repo is ok when the file exists and is new; without it, no-change."""
import time
from conftest import lane, point_root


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
