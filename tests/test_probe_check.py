"""Probe check_fails_on_base / output_gate check_failed behaviour."""
import os, pathlib, subprocess, sys, time
from conftest import mkrepo, git


def _get_last_commit_text(repo, file_rel):
    """Get the text of the last committed version of a file."""
    result = git(repo, "show", f"HEAD:{file_rel}", input="", check=False)
    if isinstance(result, str):
        return result
    return result.stdout if result.returncode == 0 else None


def _make_stack(tmp_path, monkeypatch):
    import json, importlib, tempfile
    from swarm.core import paths
    root = tmp_path / "root"; root.mkdir()
    for d in ("queue","taken","done","out","work","live"):
        (root/d).mkdir()
    (root/"STATUS.tsv").write_text("")
    cfg = tmp_path / "cfg"; cfg.mkdir()
    r = {
        "lanes": {"free": {"tool":"opencode","model":"test/m","gateway":"test","privacy":"any","cap":3,"time_limit_s":3600,"cost":"t"}},
        "kinds": {"build":["free"]},
        "repos": {"workspace": str(cfg/"workspace"), "public":[], "safe":[], "private":[], "shared_dirs":[]},
        "quota": {"go_stop_percent": {}},
        "schedule": {"total":8,"step_s":60,"spacing_s":0,"limit_s":3600,"hard_limit_s":5400,"load_stop":1e9,"load_resume":1e9,"host_jobs":99},
        "tuning": {"max_attempts":4,"rate_attempts":4,"go_max_age_s":5*3600,"meter_retry_s":300,"mem_reserve_kb":1_000_000,"heavy_bytes":10_000_000,"hamster_max":26000,"default_priority":5,"provider_retry_s":60,"after_grace_s":120,"stream_quiet_s":20,"stall_work_s":300,"stall_review_s":900,"stall_devin_s":1800},
        "tick": {"offload_load":1e9,"offload_jobs":99,"daily_usd":10},
        "limits": {"job_mem_max":"4G"},
        "agent37": {"pool_max": 0},
        "site": {"launcher":"launcher-a","coordinator":"coordinator-a","fallback":"status-desk","session_prefix":"mux_"},
    }
    (cfg/"routing.json").write_text(json.dumps(r))
    monkeypatch.setenv("SWARM_ROUTING", str(cfg/"routing.json"))
    monkeypatch.setenv("SWARM_ROOT", str(root))
    monkeypatch.setattr(paths, "ROOT", paths.state_root())
    importlib.import_module("swarm.cli")
    run = importlib.import_module("swarm.app").runner()
    # Patch boxes directly since runner doesn't have .swarm attribute
    import swarm.core.gates as gates_mod
    monkeypatch.setattr(gates_mod.subprocess, "run", subprocess.run)
    import swarm.boxes.agent37 as agent37_mod
    monkeypatch.setattr(agent37_mod, "available", lambda: False)
    import swarm.boxes.offload as offload_mod
    monkeypatch.setattr(offload_mod, "mem_avail", lambda: 64_000_000)
    import swarm.core.notify as notify_mod
    monkeypatch.setattr(notify_mod, "completion_push", lambda *a, **k: None)
    return root, run


def setup_repo_with_test(repo, test_content, commit_msg):
    """Helper: write test file. Only commit if content changed."""
    tests_dir = repo / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    test_file = tests_dir / "test_x.py"
    old_text = _get_last_commit_text(repo, "tests/test_x.py")
    test_file.write_text(test_content)
    git(repo, "add", "-A")
    # Only commit if content actually changed
    if isinstance(old_text, str) and old_text != test_content:
        git(repo, "commit", "-qm", commit_msg)
    elif not isinstance(old_text, str) and old_text != test_content:
        git(repo, "commit", "-qm", commit_msg)


def test_probe_base_fails_same_way_excused(tmp_path, monkeypatch):
    """When base and branch have the same failing test, check_fails_on_base excuses the job."""
    root, run = _make_stack(tmp_path, monkeypatch)
    repo = mkrepo(tmp_path / "repo")
    # base: a failing test
    setup_repo_with_test(repo, "def test_bad():\n    assert 1 == 2\n", "base fails")
    base = git(repo, "rev-parse", "HEAD").strip()
    # Write same failing test content to the working tree (simulates the branch)
    setup_repo_with_test(repo, "def test_bad():\n    assert 1 == 2\n", "branch same fail")
    tree = (str(repo), str(repo), "lane/x-swarm", base)
    cmd = "python3 -m pytest tests/test_x.py -q"
    task = {"id": "probe-1", "cwd": str(repo), "brief": "fix\n", "opts": {"check": cmd}, "t_start": time.time()-10, "tree": tree}
    # monkeypatch gates subprocess to run pytest for real
    import swarm.core.gates as gates
    real_run = subprocess.run
    def fake(argv, **kw):
        return real_run(argv, **kw)
    monkeypatch.setattr(gates.subprocess, "run", fake)
    # ensure boxrun not used: make which return None
    monkeypatch.setattr(__import__('shutil', fromlist=['which']), 'which', lambda n: None)
    why = run.output_gate(task, "ok")
    print("BASE-FAILS-SAME ->", why, "| check_tail:", task.get("check_tail"), "| base_failed:", task.get("check_base_failed"))
    assert why is None, f"expected excused, got {why}"


def test_probe_base_passes_job_fails_check_failed(tmp_path, monkeypatch):
    """When base passes but branch fails, output_gate returns 'fail check_failed'."""
    root, run = _make_stack(tmp_path, monkeypatch)
    repo = mkrepo(tmp_path / "repo")
    # base: passing test
    setup_repo_with_test(repo, "def test_good():\n    assert 1 == 1\n", "base passes")
    base = git(repo, "rev-parse", "HEAD").strip()
    # Write failing test content to the working tree (simulates the branch)
    setup_repo_with_test(repo, "def test_bad():\n    assert 1 == 2\n", "branch fails")
    tree = (str(repo), str(repo), "lane/y-swarm", base)
    cmd = "python3 -m pytest tests/test_x.py -q"
    task = {"id": "probe-2", "cwd": str(repo), "brief": "fix\n", "opts": {"check": cmd}, "t_start": time.time()-10, "tree": tree}
    import swarm.core.gates as gates
    import subprocess
    monkeypatch.setattr(gates.subprocess, "run", subprocess.run)
    monkeypatch.setattr(__import__('shutil', fromlist=['which']), 'which', lambda n: None)
    why = run.output_gate(task, "ok")
    print("BASE-PASSES-JOB-FAILS ->", why)
    assert why == "fail check_failed", f"expected fail check_failed, got {why}"
