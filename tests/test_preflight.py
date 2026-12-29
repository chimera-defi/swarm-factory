"""Unit tests for the opt-in in-worker pre-flight verification module."""
import pathlib

from conftest import git, mkrepo

from swarm.core.preflight import PreflightFinding, format_repair_prompt, preflight_enabled, run_preflight


def _repo(tmp_path):
    repo = mkrepo(tmp_path / "repo")
    return repo, git(repo, "rev-parse", "HEAD").strip()


def _commit(repo, edits, message="change"):
    for name, text in edits.items():
        p = repo / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").strip()


def test_clean_diff_passes_all_checks(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/a.py": "def add(a, b):\n    return a + b\n", "README.md": "hello\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/a.py README.md\n" % repo)
    assert res.ok
    assert res.findings == []
    assert set(res.checks_run) == {"noop", "syntax", "secrets", "stray_reports", "paths"}
    assert res.elapsed_s >= 0
    assert format_repair_prompt(res) == ""


def test_unexpected_noop_flags_unless_expected(tmp_path):
    repo, base = _repo(tmp_path)
    brief = "cwd: %s\nlane: any\n" % repo
    res = run_preflight(repo, base, brief)
    assert not res.ok
    assert [f.check for f in res.findings] == ["noop"]
    ok = run_preflight(repo, base, brief, noop_expected=True)
    assert ok.ok
    assert ok.findings == []
    assert format_repair_prompt(res).startswith("Pre-flight verification failed")


def test_syntax_error_in_python_and_shell(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"bad.py": "def broken(:\n    pass\n", "bad.sh": "if true; then\n  echo hi\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    checks = [(f.check, f.path) for f in res.findings]
    assert ("syntax", "bad.py") in checks
    assert ("syntax", "bad.sh") in checks
    assert all(isinstance(f, PreflightFinding) for f in res.findings)


def test_leaked_secret_is_flagged_without_repeating_value(tmp_path):
    repo, base = _repo(tmp_path)
    value = "sk-" + "test1234567890"
    _commit(repo, {"secret.py": f"token = '{value}'\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    assert any(f.check == "secrets" and "secret.py:1" in f.message for f in res.findings)
    assert value not in " ".join(f.message for f in res.findings)
    prompt = format_repair_prompt(res)
    assert "secrets" in prompt and value not in prompt


def test_secret_findings_deduplicate_same_hit_across_scanners(tmp_path, monkeypatch):
    from swarm.core import preflight

    repo, base = _repo(tmp_path)
    _commit(repo, {"dup.txt": "placeholder\n"})
    monkeypatch.setattr(preflight.leaks, "found_in_lines", lambda lines: ["tok-marker in dup.txt:1"])
    monkeypatch.setattr(preflight.privacy, "privacy_unsafe", lambda text: [(1, "tok-marker")] if "placeholder" in text else [])
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    secret_hits = [f for f in res.findings if f.check == "secrets"]
    assert len(secret_hits) == 1
    assert secret_hits[0].message == "secret/private value: tok-marker in dup.txt:1"


def test_private_host_value_is_flagged_reusing_leaks(tmp_path):
    repo, base = _repo(tmp_path)
    host = ".".join(map(str, (8, 8, 4, 4)))
    _commit(repo, {"host.txt": f"server = {host}\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert not res.ok
    assert any(f.check == "secrets" and "server address in host.txt:1" in f.message for f in res.findings)


def test_stray_report_artifacts_flagged_unless_requested(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"priv_reports/notes.md": "private\n", "fx-dump.md": "x\n", "REVIEW_extra.md": "y\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    stray = sorted(f.path for f in res.findings if f.check == "stray_reports")
    assert stray == ["REVIEW_extra.md", "fx-dump.md", "priv_reports/notes.md"]
    requested = run_preflight(repo, base, "cwd: %s\nlane: any\nWrite priv_reports/notes.md and fx-dump.md and REVIEW_extra.md\n" % repo)
    assert not any(f.check == "stray_reports" for f in requested.findings)


def test_out_of_scope_path_flagged_and_declared_test_allowed(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/a.py": "x = 1\n", "tests/test_a.py": "def test_a():\n    assert True\n", "other/b.py": "y = 2\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/a.py tests/test_a.py\n" % repo)
    assert not res.ok
    scope = [f for f in res.findings if f.check == "paths"]
    assert [f.path for f in scope] == ["other/b.py"]


def test_test_files_and_requirements_are_not_flagged_out_of_scope(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/a.py": "x = 1\n", "tests/test_new.py": "def test_new():\n    assert True\n",
                   "pkg/tests/test_pkg.py": "def test_pkg():\n    assert True\n", "REQUIREMENTS.md": "| row |\n",
                   "other/b.py": "y = 2\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/a.py\n" % repo)
    assert [f.path for f in res.findings if f.check == "paths"] == ["other/b.py"]


def test_declared_paths_allow_directory_and_glob(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"src/pkg/mod.py": "x = 1\n", "tests/test_mod.py": "y = 2\n"})
    res = run_preflight(repo, base, "cwd: %s\nlane: any\npaths: src/ tests/test_*.py\n" % repo)
    assert res.ok
    assert not any(f.check == "paths" for f in res.findings)


def test_preflight_toggle_defaults_off(tmp_path):
    assert preflight_enabled({"verify": {"preflight": True}}) is True
    assert preflight_enabled({}) is False
    assert preflight_enabled({"verify": {"preflight": False}}) is False


def test_secret_in_uncommitted_or_untracked_file_is_flagged(tmp_path):
    repo, base = _repo(tmp_path)
    value = "sk-" + "test1234567890"
    (repo / "untracked.py").write_text(f"token = '{value}'\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    assert any(f.check == "secrets" and "untracked.py:1" in f.message for f in res.findings)
    _commit(repo, {"tracked.py": "x = 1\n"})
    value2 = "sk-" + "test0987654321"
    (repo / "tracked.py").write_text(f"token = '{value2}'\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo)
    assert any(f.check == "secrets" and "tracked.py:1" in f.message for f in res.findings)


def test_gitignored_stray_reports_are_still_flagged(tmp_path):
    repo, _ = _repo(tmp_path)
    _commit(repo, {".gitignore": "priv_reports/\nfx-*.md\nREVIEW_*.md\n"})
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / "priv_reports").mkdir()
    (repo / "priv_reports" / "notes.md").write_text("private\n")
    (repo / "fx-dump.md").write_text("x\n")
    (repo / "REVIEW_extra.md").write_text("y\n")
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    stray = sorted(f.path for f in res.findings if f.check == "stray_reports")
    assert stray == ["REVIEW_extra.md", "fx-dump.md", "priv_reports/notes.md"]


def test_negated_brief_mention_does_not_request_stray_report(tmp_path):
    repo, base = _repo(tmp_path)
    _commit(repo, {"priv_reports/old.md": "private\n", "src.py": "x = 1\n"})
    brief = "cwd: %s\nlane: any\nNever touch priv_reports/old.md; write src.py\n" % repo
    res = run_preflight(repo, base, brief)
    assert [f.path for f in res.findings if f.check == "stray_reports"] == ["priv_reports/old.md"]


def test_big_untracked_file_is_bounded(tmp_path):
    import time

    from swarm.core import preflight

    repo, base = _repo(tmp_path)
    big = repo / "big.bin"
    with open(big, "wb") as fh:
        fh.write((b"a" * 1023 + b"\n") * 4096)
        fh.seek(32 * 1024 * 1024)
        fh.write(b"tail\n")
    lines = preflight._untracked_lines(str(repo), 5)
    assert sum(len(text) for _, _, text in lines) <= preflight._MAX_UNTRACKED_CHARS + 1024
    assert len(lines) <= preflight._MAX_UNTRACKED_LINES + 1
    started = time.monotonic()
    res = run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True)
    assert res.ok
    assert time.monotonic() - started < 5


def test_the_time_limit_reaches_the_diff_scan(tmp_path, monkeypatch):
    from swarm.core import preflight

    repo, base = _repo(tmp_path)
    seen = []
    monkeypatch.setattr(preflight.leaks, "worktree_lines", lambda wt, sha, timeout: seen.append(timeout) or [])
    run_preflight(repo, base, "cwd: %s\nlane: any\n" % repo, noop_expected=True, timeout_s=7)
    assert len(seen) == 1 and 0 < seen[0] <= 7


LANES = {"laneA": {"tool": "opencode", "model": "test/a", "gateway": "test", "cap": 1, "privacy": "any", "time_limit_s": 3600, "cost": "test"},
         "laneB": {"tool": "opencode", "model": "test/b", "gateway": "test", "cap": 1, "privacy": "any", "time_limit_s": 3600, "cost": "test"}}


def _job_env(swarm_stack, tmp_path, fake_bin, mode):
    from fixtures_retry import boot, fake_opencode, put_brief
    stack = swarm_stack(LANES, verify={"preflight": mode, "preflight_share": 100})
    root, run = boot(stack, fake_bin)
    repo = mkrepo(tmp_path / "repo")
    return stack, root, run, repo, boot, fake_opencode, put_brief


def _receipt(root, job):
    import json
    return json.loads((root / "out" / f"{job}.json").read_text())


def test_off_changes_nothing(swarm_stack, tmp_path, fake_bin):
    stack, root, run, repo, boot, fake_opencode, put_brief = _job_env(swarm_stack, tmp_path, fake_bin, "off")
    fake_opencode(fake_bin, "printf 'def broken(:\n    pass\n' > bad.py\ngit add bad.py\ngit -c user.name=t -c user.email=t@t commit -qm work\n")
    put_brief(root / "queue", "pf-off", repo, "Fix the bug in foo.py and commit it.")
    from fixtures_retry import worker_once
    worker_once(run, root, "laneA")
    assert (root / "queue" / "rv-pf-off.md").exists(), "off still queues the review"
    assert not list((root / "queue").glob("pf-off-retry*.md"))
    assert not _receipt(root, "pf-off").get("preflight")


def test_shadow_records_and_still_queues_review(swarm_stack, tmp_path, fake_bin):
    stack, root, run, repo, boot, fake_opencode, put_brief = _job_env(swarm_stack, tmp_path, fake_bin, "shadow")
    fake_opencode(fake_bin, "printf 'def broken(:\n    pass\n' > bad.py\ngit add bad.py\ngit -c user.name=t -c user.email=t@t commit -qm work\n")
    put_brief(root / "queue", "pf-shadow", repo, "Fix the bug in foo.py and commit it.")
    from fixtures_retry import worker_once
    worker_once(run, root, "laneA")
    assert (root / "queue" / "rv-pf-shadow.md").exists(), "shadow only records"
    rec = _receipt(root, "pf-shadow")["preflight"]
    assert rec["mode"] == "shadow" and rec["arm"] == "on" and rec["ok"] is False
    assert rec["failed"] == ["syntax"] and rec["repaired"] is False and rec["elapsed_s"] >= 0
    assert not list((root / "queue").glob("pf-shadow-retry*.md"))


def test_enforce_gives_one_repair_turn_then_reviews_when_fixed(swarm_stack, tmp_path, fake_bin):
    stack, root, run, repo, boot, fake_opencode, put_brief = _job_env(swarm_stack, tmp_path, fake_bin, "enforce")
    fake_opencode(fake_bin, "if grep -q broken bad.py 2>/dev/null; then printf 'def ok():\n    return 1\n' > bad.py; "
                            "else printf 'def broken(:\n    pass\n' > bad.py; fi\n"
                            "git add -A\ngit -c user.name=t -c user.email=t@t commit -qm work\n")
    put_brief(root / "queue", "pf-fix", repo, "Fix the bug in foo.py and commit it.")
    from fixtures_retry import worker_once
    worker_once(run, root, "laneA")
    retry = root / "queue" / "pf-fix-retry.md"
    assert retry.exists() and "Pre-flight verification failed" in retry.read_text() and "syntax" in retry.read_text()
    assert not list((root / "queue").glob("rv-*.md")), "the first failing attempt queues no review"
    first = _receipt(root, "pf-fix")["preflight"]
    assert first["mode"] == "enforce" and first["arm"] == "on" and first["ok"] is False and first["failed"] == ["syntax"]
    worker_once(run, root, "laneA")
    assert any(p.name.startswith("rv-") for p in (root / "queue").glob("*.md")), "fixed repair is reviewed"
    assert not list((root / "queue").glob("pf-fix-retry*.md")), "exactly one repair turn"
    repaired = _receipt(root, "pf-fix-retry")["preflight"]
    assert repaired["ok"] is True and repaired["repaired"] is True


def test_enforce_still_broken_keeps_branch_and_queues_no_review(swarm_stack, tmp_path, fake_bin):
    stack, root, run, repo, boot, fake_opencode, put_brief = _job_env(swarm_stack, tmp_path, fake_bin, "enforce")
    fake_opencode(fake_bin, "printf 'def broken(:\n    pass\n' > bad.py\necho \"# $(git rev-parse --short HEAD)\" >> bad.py\ngit add bad.py\ngit -c user.name=t -c user.email=t@t commit -qm work\n")
    put_brief(root / "queue", "pf-bad", repo, "Fix the bug in foo.py and commit it.")
    from fixtures_retry import worker_once
    worker_once(run, root, "laneA")
    worker_once(run, root, "laneA")
    assert not list((root / "queue").glob("rv-*.md")), "still failing queues no review"
    branches = git(repo, "branch", "--list", "lane/*")
    assert "lane/pf-bad-swarm" in branches, "the original branch is kept"
    rec = _receipt(root, "pf-bad-retry")
    assert rec["result"] == "fail preflight:syntax" and rec["cause"] == "preflight:syntax"
    assert rec["preflight"]["ok"] is False and rec["preflight"]["failed"] == ["syntax"]


def test_crash_in_preflight_lets_the_job_through(swarm_stack, tmp_path, fake_bin, monkeypatch):
    stack, root, run, repo, boot, fake_opencode, put_brief = _job_env(swarm_stack, tmp_path, fake_bin, "enforce")
    from swarm.core import preflight
    monkeypatch.setattr(preflight, "run_preflight", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    fake_opencode(fake_bin, "printf 'x = 1\n' > ok.py\ngit add ok.py\ngit -c user.name=t -c user.email=t@t commit -qm work\n")
    put_brief(root / "queue", "pf-crash", repo, "Fix the bug in foo.py and commit it.")
    from fixtures_retry import worker_once
    worker_once(run, root, "laneA")
    assert (root / "queue" / "rv-pf-crash.md").exists(), "a crashing preflight never holds the review"
    rec = _receipt(root, "pf-crash")["preflight"]
    assert rec["ok"] is True and rec["failed"] == [] and rec["error"] == "RuntimeError"


def test_same_base_id_always_gets_the_same_arm():
    from swarm.core import preflight, prompt
    assert preflight.arm_for("pf-arm-1", 50) == preflight.arm_for("pf-arm-1-retry", 50)
    assert preflight.arm_for("pf-arm-1", 50) == preflight.arm_for("pf-arm-1-cont", 50)
    assert preflight.arm_for("pf-arm-1", 100) == "on" and preflight.arm_for("pf-arm-1", 0) == "control"
    for i in range(50):
        tid = f"job-{i}"
        assert preflight.arm_for(tid, 50) == ("on" if prompt.trial_arm(tid, "preflight", 0.5) else "control")


def test_preflight_stats_counts_both_arms_with_reviews_and_retries(tmp_path, monkeypatch):
    import datetime as dt, json
    from swarm.core import telemetry as T
    from swarm.addons import views
    routing = tmp_path / "routing.json"; routing.write_text(json.dumps({"lanes": {}}))
    monkeypatch.setattr(T, "ROOT", tmp_path)
    monkeypatch.setattr(T.routing, "PATH", routing)
    out = tmp_path / "out"; out.mkdir()
    con = T.connect()
    now = dt.datetime.now(dt.timezone.utc)
    iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    for job, landed, fresh in (("a", 1, 100), ("a-retry", 0, 20), ("rv-a", 0, 30), ("c", 0, 40), ("b", 1, 200)):
        con.execute("INSERT INTO jobs (id,job,lane,kind,brief_type,queued,started,ended,ok,success,landed,tok_in_fresh,tok_output) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (job, job, "fw", "work", "build", iso, iso, iso, 1, 1, landed, fresh, 0))
    con.commit(); con.close()
    (out / "a.json").write_text(json.dumps({"task": "a", "lane": "fw", "end": iso, "preflight": {"mode": "enforce", "arm": "on", "ok": False, "failed": ["syntax"], "repaired": False, "elapsed_s": 0.1}}))
    (out / "a-retry.json").write_text(json.dumps({"task": "a-retry", "lane": "fw", "end": iso, "preflight": {"mode": "enforce", "arm": "on", "ok": True, "failed": [], "repaired": True, "elapsed_s": 0.1}}))
    (out / "c.json").write_text(json.dumps({"task": "c", "lane": "fw", "end": iso, "preflight": {"mode": "enforce", "arm": "on", "ok": False, "failed": ["syntax"], "repaired": False, "elapsed_s": 0.1}}))
    (out / "b.json").write_text(json.dumps({"task": "b", "lane": "fw", "end": iso, "preflight": {"mode": "enforce", "arm": "control", "ok": True, "failed": [], "repaired": False, "elapsed_s": 0.0}}))
    got = views.preflight_stats(T, "24h")
    on, control = got["on"], got["control"]
    assert on["jobs"] == 3 and on["landed"] == 1
    assert on["fresh_tokens_per_landed_job"] == 190, on
    assert on["failures"] == {"syntax": 2} and on["repairs_worked"] == 1
    assert control["jobs"] == 1 and control["landed"] == 1 and control["fresh_tokens_per_landed_job"] == 200


def test_changed_git_calls_share_one_budget(tmp_path, monkeypatch):
    from swarm.core import preflight
    seen = []
    ticks = iter((0, 1, 2, 3))
    monkeypatch.setattr(preflight.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(preflight, "_git", lambda wt, args, timeout: (seen.append(timeout) or 0, ""))
    preflight._changed(tmp_path, "HEAD", 5)
    assert seen == [4, 3, 2]
