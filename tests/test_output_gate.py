# merged from test_pc_outputs_1231.py
"""A missing output names the file and reason in the row, and a brief-named REPORT path reaches the prompt."""
import time
from conftest import lane, mkrepo, point_root


def test_output_gate_records_the_missing_or_stale_output_in_the_row_detail(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    out = repo / "REPORT.md"
    task = {"id": "trace-1199-building-1231", "cwd": str(repo), "brief": "Write the report.\n", "opts": {"output": str(out)}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") == "fail missing_output"
    assert task["check_tail"] == f"output file {out} is missing"
    out.write_text("old\n")
    task["t_start"] = time.time() + 60
    assert run.output_gate(task, "ok") == "fail stale_output"
    assert task["check_tail"] == f"output file {out} is older than the job start"


def test_output_gate_records_a_missing_report_named_in_the_brief_body(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "trace-1199-meshproof-1231", "cwd": str(repo), "brief": "Trace the ask.\nREPORT: research/TRACE.md\n", "opts": {}, "t_start": time.time() - 10}
    assert run.output_gate(task, "ok") == "fail missing_output"
    assert task["check_tail"] == "output file research/TRACE.md is missing"


def test_job_prompt_names_an_output_declared_in_the_brief_body(swarm_stack):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    tree = ("/r", "/r/work/x", "lane/trace-1199-swarmmap-1231-swarm", "HEAD")
    brief = "Trace the ask.\nREPORT: research/swarmmap/TRACE.md\n"
    prompt = run.job_prompt("task", "/r", tree, 3600, False, brief)
    assert "The output path of this job is /r/work/x/research/swarmmap/TRACE.md:" in prompt


def test_missing_output_detail_keeps_the_noop_state_and_names_the_file(swarm_stack, tmp_path):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "trace-1199-building-1231", "cwd": str(repo), "brief": "Write the report.\n", "opts": {"output": "reports/TRACE.md"}, "t_start": time.time() - 10}
    assert run.build_noop(task, "no-change", "x") is True
    assert run.missing_output_detail(task) == "output file reports/TRACE.md is missing"


def test_restart_row_names_the_runner_stop_and_the_missing_output(swarm_stack, tmp_path, monkeypatch):
    stack = swarm_stack({"free": lane(cap=3)})
    run = stack.load("run")
    point_root(stack.root, run)
    ex = run._execute
    closed = []
    monkeypatch.setattr(ex, "close_job", lambda *a, **k: closed.append(k))
    repo = mkrepo(tmp_path / "repo")
    task = {"id": "trace-1199-building-1231", "cwd": str(repo), "brief": "Write one file.\nREPORT: artifacts/trace-1199/building.md\n", "opts": {}, "t_start": time.time() - 5}
    monkeypatch.setattr(ex.pools, "STOPPING", [True])
    ex.restart_row("free", task, None)
    assert closed[-1]["row_extra"][0].endswith("(runner stopped; output file artifacts/trace-1199/building.md is missing)")
    monkeypatch.setattr(ex.pools, "STOPPING", [False])
    ex.restart_row("free", task, None)
    assert closed[-1]["row_extra"][0].endswith("(output file artifacts/trace-1199/building.md is missing)")
    assert "runner stopped" not in closed[-1]["row_extra"][0]
