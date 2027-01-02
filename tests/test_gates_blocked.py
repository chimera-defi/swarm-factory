"""blocked_report: a box run blocked on host data never half-passes when the data is absent."""
import os, pathlib, sys, time, types

import pytest

from conftest import lane, mkrepo
from fixtures_retry import boot, fake_opencode, put_brief, rows_for, states, worker_once

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def _keep_the_runner():
    """_wired() injects a stub runner; later test files need the real one back."""
    import swarm.core.gates as gates
    was = gates._run, gates.RULINGS
    yield
    gates._run, gates.RULINGS = was


def _wired(git_names):
    import swarm.core.gates as gates
    run = types.SimpleNamespace(git=lambda cwd, cmd, *a: git_names if cmd == "diff" else "", routing=types.SimpleNamespace(RULINGS=None))
    gates.configure(run)
    return gates


def test_final_blocked_with_code_commits_is_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("BLOCKED: NO HOST DATA\n", tree, "HEAD")
    assert out[0] in ("all", "part") and out[1], out


def test_missing_path_this_host_has_is_part(tmp_path):
    p = tmp_path / "hostdata"; p.write_text("x")
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = f"BLOCKED: missing {p} not mounted"
    out = gates.blocked_report(line + "\nDone.\n", tree, "HEAD")
    assert out == ("part", line), out


def test_missing_path_absent_even_on_host_keeps_code(tmp_path):
    gone = tmp_path / "gone"; assert not gone.exists()
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = f"BLOCKED: {gone} does not exist"
    out = gates.blocked_report(line + "\n", tree, "HEAD")
    assert out[0] == "part" and gone.name in out[1], out


def test_md_only_blocked_final_is_all(tmp_path):
    gates = _wired("report.md\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("BLOCKED: NO HOST DATA\n", tree, "HEAD")
    assert out[0] == "all", out


def test_pathless_no_host_data_mid_report_blocks_and_keeps_code(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    out = gates.blocked_report("Done.\nNO HOST DATA\n", tree, "HEAD")
    assert out[0] == "part" and "NO HOST DATA" in out[1], out


def test_clean_run_is_not_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("Done, all good.\n", tree, "HEAD") == ("", "")


def test_blocked_none_is_not_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("BLOCKED: none\n", tree, "HEAD") == ("", "")


@pytest.mark.parametrize("names,answer", [
    ("feature.py", "Committed. Tests pass.\n- Blocked requests with a missing header now return 403."),
    ("feature.py", "**Blocked users** absent from the list are handled."),
    ("DOMAINS.md", "Blocked-domain list is now documented in DOMAINS.md; committed."),
    ("DOMAINS.md", "Blocked jobs: 3 of 40 this week, table committed in DOMAINS.md."),
    ("feature.py", "BLOCKED rows no longer hide missing briefs. Fixed, tests pass."),
])
def test_blocked_prose_is_not_a_verdict(tmp_path, names, answer):
    assert _wired(names).blocked_report(answer, (None, tmp_path), "HEAD") == ("", "")


def test_missing_linter_side_note_keeps_build(tmp_path):
    answer = "Built and committed.\nBLOCKED: ruff not found on this box, lint skipped."
    assert _wired("feature.py").blocked_report(answer, (None, tmp_path), "HEAD") == ("", "")


def test_unknown_diff_cannot_authorize_reset(tmp_path):
    assert _wired(None).blocked_report("Blocked: missing input", (None, tmp_path), "HEAD")[0] == "part"


def test_rename_to_report_keeps_source_change(tmp_path):
    from conftest import git, mkrepo
    (tmp_path / "source.py").write_text("value = 1\n")
    repo = mkrepo(tmp_path)
    git(repo, "mv", "source.py", "report.md")
    git(repo, "commit", "-qm", "rename")
    gates = _wired("")
    gates._run.git = git
    assert gates.blocked_report("Blocked: missing input", (None, repo), "HEAD^")[0] == "part"


def test_title_case_blocked_report_only_job_is_not_ok(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo 'Blocked: NO HOST DATA' | tee report.md\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm report\nexit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "blind", repo, "Sweep the branches and write REPORT.md.\n", extra="output: report.md\nreview: none\n")

    worker_once(run, root, "laneA")
    from swarm.core import history as sr
    assert "ok" not in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) != "ok"
    assert (root / "queue" / "blind-retry.md").exists(), "a blocked host run gets one retry, not ok"

    worker_once(run, root, "laneA")
    assert "fail blocked" in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) == "fail"
    assert not list((root / "queue").glob("blind*")), "the retry must stop, never keep looping"


def test_a_blocked_box_result_gets_one_retry_not_a_lane_loop(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    from swarm.core import worker
    repo = mkrepo(tmp_path / "repo")
    f = put_brief(root / "queue", "boxblind", repo, "Sweep the branches and write REPORT.md.\n", extra="output: report.md\nreview: none\n")
    task = {"id": "boxblind", "cwd": str(repo), "brief": "Sweep.", "file": f, "opts": {"output": "report.md", "review": "none"}, "t_start": time.time() - 10}
    run.pools.active["laneA"] = 1
    worker._finish("laneA", task, "fail blocked", "BLOCKED: NO HOST DATA", "-", time.time() - 5)
    assert "fail blocked" in states(run, "boxblind"), states(run, "boxblind")
    retry = root / "queue" / "boxblind-retry.md"
    assert retry.exists() and "Previous attempt ended ok but blocked" in retry.read_text(), "a blocked box result gets the same one retry as a host blocked run"
    run.load_tried()
    assert not run.tried.get(run.base("boxblind")), "a blocked gate failure spends no lane attempt"


def test_review_ask_asks_whether_the_asked_thing_was_done_first():
    from swarm.core import history as sr
    ask = sr.RV_ASK.lower()
    assert "was the asked thing done" in ask
    assert ask.index("was the asked thing done") < ask.index("read the diff")


def test_host_blocked_report_never_ends_ok_and_stops_after_one_retry(swarm_stack, tmp_path, fake_bin):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo 'BLOCKED: NO HOST DATA' | tee report.md\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm report\nexit 0\n")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "blind", repo, "Sweep the branches and write REPORT.md.\n", extra="output: report.md\nreview: none\n")

    worker_once(run, root, "laneA")
    from swarm.core import history as sr
    assert "ok" not in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) != "ok"
    assert (root / "queue" / "blind-retry.md").exists(), "a blocked host run gets one retry, not ok"

    worker_once(run, root, "laneA")
    assert "fail blocked" in states(run, "blind"), states(run, "blind")
    assert sr.report_outcome(rows_for(run, "blind")[-1]) == "fail"
    assert not list((root / "queue").glob("blind*")), "the retry must stop, never keep looping"


def test_a_check_that_fails_on_the_base_is_noted_not_blamed(swarm_stack, tmp_path, fake_bin, capsys):
    stack = swarm_stack({"laneA": lane(tool="opencode", model="test/a", gateway="test", cap=1, privacy="any")})
    root, run = boot(stack, fake_bin)
    fake_opencode(fake_bin, "echo x > feat.txt\ngit add -A\ngit -c user.name=t -c user.email=t@t commit -qm feat\necho ok")
    repo = mkrepo(tmp_path / "repo")
    put_brief(root / "queue", "basefail", repo, "Do the work.\n",
              extra='check: python3 -c "import sys; print(\'FAIL always\'); sys.exit(1)"\nreview: none\n')
    worker_once(run, root, "laneA")
    last = rows_for(run, "basefail")[-1]
    assert last[3] == "ok" and "check failed on the base too" in last[4], last
    from swarm.addons import views
    views.job_show(root, "basefail", "done", root / "done" / "basefail.md", {"lane": "laneA"}, lambda *a: "")
    out = capsys.readouterr().out
    assert "failed on the base too" in out, out
    ref = pathlib.Path(__file__).resolve().parents[1] / "docs/REFERENCE.md"
    assert "check failed on the base too" in ref.read_text()
def test_box_run_says_host_data_missing_without_blocked_word(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = "the job needs /etc/hostname data: missing on this box, result cannot be read"
    out = gates.blocked_report(line + "\nDone.\n", tree, "HEAD", box=True)
    assert out[0] == "part" and "hostname" in out[1], out


def test_box_run_missing_usual_place_is_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = "could not read /etc/hostname: no such file on this box"
    out = gates.blocked_report("VERDICT: land\n" + line + "\n", tree, "HEAD", box=True)
    assert out[0] == "part" and "hostname" in out[1], out


def test_box_run_success_naming_host_path_is_not_blocked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    assert gates.blocked_report("Checked /etc/hostname, wrote report.md, committed.\n", tree, "HEAD", box=True) == ("", "")


def test_host_run_missing_host_path_stays_unchecked(tmp_path):
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = "the job needs /etc/hostname data: missing on this box"
    assert gates.blocked_report(line + "\n", tree, "HEAD") == ("", "")


def test_missing_word_far_from_a_host_path_is_not_a_host_data_block(tmp_path, monkeypatch):
    import swarm.core.gates as gates
    key = pathlib.Path("/tmp") / f"sw916_hostkey_{os.getpid()}"; key.write_text("x")
    try:
        monkeypatch.setattr(gates, "_SKIP_HOST_ROOTS", ())
        gates = _wired("feature.py\n")
        line = f"Found key at `{key}` is present while it is missing."
        assert gates.blocked_report(line + "\n", (None, tmp_path / "repo"), "HEAD", box=True) == ("", "")
        near = f"missing {key} not mounted"
        assert gates.blocked_report(near + "\n", (None, tmp_path / "repo"), "HEAD", box=True)[0] == "part"
    finally:
        key.unlink()


def test_check_output_and_blocked_verdict_scrub_host_env_secrets(tmp_path, monkeypatch):
    import swarm.core.gates as gates
    token = "hostenvsecretvalue123456"
    monkeypatch.setenv("HOST_TEST_TOKEN", token)
    rc, out = gates.run_check("echo $HOST_TEST_TOKEN", str(tmp_path), dict(os.environ))
    assert rc == 0 and token not in out and "[redacted]" in out
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    status, why = gates.blocked_report(f"BLOCKED: missing host data with {token}\nDone.\n", tree, "HEAD")
    assert status == "part" and token not in why and "[redacted]" in why


def test_check_env_drops_variables_holding_a_secrets_dir_key(tmp_path, monkeypatch):
    import swarm.core.gates as gates
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    key = "dirkeysecretvalue123456"
    (secrets_dir / "lane.key").write_text(key + "\n")
    monkeypatch.setenv("SWARM_SECRETS_DIR", str(secrets_dir))
    monkeypatch.setenv("HOST_TEST_DROPPED", key)
    monkeypatch.setenv("HOST_TEST_KEPT", "plainvalue")
    env = gates.check_env()
    assert "HOST_TEST_DROPPED" not in env and env.get("HOST_TEST_KEPT") == "plainvalue"


def test_host_data_missing_line_scrubs_a_secret_straddling_the_tail_limit(tmp_path, monkeypatch):
    import swarm.core.gates as gates
    token = "hostenvsecretvalue123456"
    monkeypatch.setenv("HOST_TEST_TOKEN", token)
    gates = _wired("code.py\n")
    tree = (str(tmp_path), str(tmp_path), "lane/x-swarm", "HEAD")
    line = "missing /etc/hostname " + "x" * 168 + token
    out = gates.blocked_report(line + "\n", tree, "HEAD", box=True)
    assert out[0] == "part" and token[:10] not in out[1] and len(out[1]) <= 200
