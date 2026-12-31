"""boxes/mirror: a host path counts as mirrored only while the box says so and holds what the brief reads."""
import hashlib, importlib.util, json, pathlib, shutil, subprocess, types

import pytest

from conftest import mkrepo

import datetime as dt

from swarm.boxes import mirror
from swarm.core import config
from swarm.core import mirror as core_mirror


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()


def box(manifest):
    out = types.SimpleNamespace(returncode=0 if manifest else 1, stdout=json.dumps(manifest or {}).encode())
    return types.SimpleNamespace(available=lambda: True, host=lambda: "box", _ssh=lambda *a, **k: out)


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)


def configure(monkeypatch, tmp_path, **ssh):
    p = tmp_path / "mirror-routing.json"
    p.write_text(json.dumps({"sandbox": {"ssh": {"mirror": "/srv/mirror", **ssh}}})); monkeypatch.setattr(config, "PATH", p)


@pytest.fixture
def world(tmp_path):
    home = tmp_path / "home"; repo = mkrepo(home / "sib"); (home / "c.json").write_text("{}")
    head = git(repo, "rev-parse", "HEAD")
    m = {"repos": {"sib": {"head": head, "refs": {"main": head}}}, "files": {"c.json": hashlib.sha256(b"{}").hexdigest()}}
    return home, repo, m


def test_nothing_is_mirrored_without_the_manifest(world):
    home, repo, _ = world
    assert not mirror.holds(box(None), repo / "a.txt", "", "", home)
    assert mirror.prelude(box(None), home / "own", home) == ""


def test_without_a_configured_mirror_nothing_is_asked_or_sent(world, tmp_path, monkeypatch, fake_bin, capsys):
    home, repo, m = world
    log = tmp_path / "started"; fake_bin.add("systemd-run", f"touch {log}\n")
    configure(monkeypatch, tmp_path, mirror="")
    assert mirror.manifest(box(m)) == {}
    mirror.tick_sync(tmp_path, "mirror_sync.py", home)
    assert not log.exists() and capsys.readouterr() == ("", "")


def test_a_mirrored_path_holds_only_while_it_reads_the_same(world):
    home, repo, m = world
    held = lambda p, text="": mirror.holds(box(m), p, "", text, home)
    assert held(repo) and held(repo / "a.txt") and held(home / "c.json")
    assert not held(home / "other")
    (repo / "new.md").write_text("x"); assert not held(repo), "untracked beside it"
    assert held(repo / "a.txt")
    (repo / "a.txt").write_text("edited"); (home / "c.json").write_text("{ }")
    assert not held(repo / "a.txt") and not held(home / "c.json")


def test_a_branch_the_box_lacks_is_not_covered(world):
    home, repo, m = world
    git(repo, "branch", "lane/new")
    assert mirror.holds(box(m), repo, "", "read it", home)
    assert not mirror.holds(box(m), repo, "", "diff main..lane/new", home)


def test_the_prelude_links_the_host_path_of_the_tree(world, tmp_path):
    home, _, m = world
    job_home = tmp_path / "jobhome"; tree = tmp_path / "tree"; tree.mkdir(); (tree / "f").write_text("ok")
    pre = mirror.prelude(box(m), home / "own", home)
    r = subprocess.run(["bash", "-c", pre + f"cat {home}/own/f ~/own/f"], cwd=tree, env={"HOME": str(job_home), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert r.stdout == "okok", r.stderr


def test_only_a_lane_that_reads_private_code_is_granted_the_mirror(monkeypatch):
    monkeypatch.setattr(mirror.pools, "LANES", {"any": (None, "g", False, 1), "pub": (None, "g", True, 1)})
    assert mirror.lane_may("any") and not mirror.lane_may("pub") and not mirror.lane_may("unknown")
    from swarm.boxes import ssh as sandbox_ssh
    asked = []
    monkeypatch.setattr(sandbox_ssh, "host", lambda: "box")
    monkeypatch.setattr(sandbox_ssh, "_jobctl", lambda *a, **k: asked.append(a) or "job1")
    sandbox_ssh.create("t"); sandbox_ssh.create("t", mirror=mirror.lane_may("pub")); sandbox_ssh.create("t", mirror=mirror.lane_may("any"))
    assert [a[4:] for a in asked] == [(), (), ("mirror",)]


def test_a_public_lane_never_leaves_the_host_for_a_mirrored_path(monkeypatch):
    from swarm.boxes import offload
    monkeypatch.setattr(offload.pools, "R", {"lanes": {"pub": {"boxes_only": True}, "any": {"boxes_only": True}}, "tick": {}})
    monkeypatch.setattr(mirror.pools, "LANES", {"any": (None, "g", False, 1), "pub": (None, "g", True, 1)})
    monkeypatch.setattr(offload, "box_available", lambda: True)
    monkeypatch.setattr(offload, "box_block_reason", lambda lane: "")
    monkeypatch.setattr(offload, "host_file_brief", lambda *a: False)
    monkeypatch.setattr(offload, "same_path_brief", lambda *a: True)
    monkeypatch.setattr(offload, "_run", types.SimpleNamespace(draining=lambda: ""))
    assert offload.offload_why("pub", {"id": "x"}) == "" and offload.offload_why("any", {"id": "x"})


@pytest.fixture
def sync():
    script = pathlib.Path(__file__).parents[1] / "scripts" / "box" / "mirror_sync.py"
    if not script.exists(): pytest.skip("this copy has no scripts/box folder")
    spec = importlib.util.spec_from_file_location("mirror_sync", script)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


def test_what_was_scanned_is_what_gets_sent(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    monkeypatch.setattr(sync, "leaks_detail", lambda *a: ("", [], True))
    before = git(repo, "rev-parse", "HEAD")
    why, info = sync.pin("repo", "sib", tmp_path / "pin")
    git(repo, "commit", "-q", "--allow-empty", "-m", "landed after the scan")
    assert why == "" and info["head"] == before and git(tmp_path / "pin", "rev-parse", "refs/heads/main") == before


def test_a_later_scan_reads_only_new_commits_and_never_skips_on_an_unknown_tip(sync, tmp_path, monkeypatch):
    mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    seen = []
    monkeypatch.setattr(sync, "leaks", lambda *a: seen.append(a[-1]) or "")
    clean = {"sib": ["0" * 40]}
    _, info = sync.pin("repo", "sib", tmp_path / "a", clean)
    assert "--not" not in seen[-1] and info["head"] in clean["sib"]
    sync.pin("repo", "sib", tmp_path / "b", clean)
    assert f"--not " in seen[-1] and info["head"] in seen[-1]


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="no gitleaks")
def test_a_secret_typed_into_a_merge_is_found(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    git(repo, "checkout", "-qb", "side"); (repo / "s").write_text("s"); git(repo, "add", "s"); git(repo, "commit", "-qm", "s")
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    fake = "ghp_" + "Zq7Lm2Xv9Rt4Kp8Wn3Bc6Yd1Hs5Fg0JaQe2U"[:36]
    (repo / "c.py").write_text(f"token = '{fake}'\n"); git(repo, "add", "c.py"); git(repo, "commit", "-qm", "merge")
    git(repo, "rm", "-q", "c.py"); git(repo, "commit", "-qm", "gone")
    assert sync.pin("repo", "sib", tmp_path / "pin")[0]


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="no gitleaks")
@pytest.mark.parametrize("typed", [True, False])
def test_an_octopus_merge_is_scanned_not_refused(sync, tmp_path, monkeypatch, typed):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    for b in ("one", "two"):
        git(repo, "checkout", "-qb", b, "main"); (repo / b).write_text(b); git(repo, "add", b); git(repo, "commit", "-qm", b)
    git(repo, "checkout", "-q", "main"); git(repo, "merge", "-q", "--no-ff", "--no-commit", "one", "two")
    if typed:
        fake = "ghp_" + "Zq7Lm2Xv9Rt4Kp8Wn3Bc6Yd1Hs5Fg0JaQe2U"[:36]
        (repo / "c.py").write_text(f"token = '{fake}'\n"); git(repo, "add", "c.py")
    git(repo, "commit", "-qm", "octopus")
    assert len(git(repo, "log", "-1", "--format=%P").split()) == 3
    if typed: git(repo, "rm", "-q", "c.py"); git(repo, "commit", "-qm", "gone")
    assert bool(sync.pin("repo", "sib", tmp_path / "pin")[0]) == typed


def test_scan_state_limits_the_next_scan_to_new_commits(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    calls = []
    monkeypatch.setattr(sync, "leaks_detail", lambda *a: calls.append(a) or ("", [], True))
    why, first = sync.pin("repo", "sib", tmp_path / "pin1")
    assert why == "" and first["scan"]["refs"]["main"] == git(repo, "rev-parse", "HEAD")
    (repo / "one").write_text("one"); git(repo, "add", "one"); git(repo, "commit", "-qm", "one")
    git(repo, "branch", "lane/one")
    (repo / "two").write_text("two"); git(repo, "add", "two"); git(repo, "commit", "-qm", "two")
    why, second = sync.pin("repo", "sib", tmp_path / "pin2", prior_scan=first["scan"])
    assert why == ""
    assert git(tmp_path / "pin2", "rev-list", "--all", "--not", "--glob=refs/scanned", "--count") == "2"
    assert any("--glob=refs/scanned" in str(x) for call in calls for x in call)


def test_a_finding_is_scanned_once_and_keeps_its_scan_state(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    calls = []
    finding = {"Fingerprint": "fp", "Commit": git(repo, "rev-parse", "HEAD"), "File": "c.py", "RuleID": "r", "StartLine": 1}
    monkeypatch.setattr(sync, "leaks_detail", lambda *a: calls.append(a) or ("leaks found: 1", [finding], True))
    why, info = sync.pin("repo", "sib", tmp_path / "pin")
    assert why and len(calls) == 1
    assert info["scan"]["leaks"] == [finding]


def test_gitleaks_exit_one_with_a_report_is_a_completed_scan_without_stderr_wording(sync, tmp_path, monkeypatch):
    script = tmp_path / "gitleaks"
    script.write_text("#!/usr/bin/env python3\n"
                      "import json, pathlib, sys\n"
                      "p = pathlib.Path(sys.argv[sys.argv.index('--report-path') + 1])\n"
                      "p.write_text(json.dumps([{'RuleID': 'r', 'File': 'c.py', 'StartLine': 3, 'Commit': 'a' * 40, 'Fingerprint': 'fp', 'Secret': 's', 'Match': 'm'}]))\n"
                      "sys.exit(1)\n")
    script.chmod(0o755)
    monkeypatch.setattr(sync, "gitleaks_bin", lambda: str(script))
    why, found, complete = sync.leaks_detail("-s", str(tmp_path))
    assert complete and why and found == [{"Fingerprint": "fp", "Commit": "a" * 40, "File": "c.py", "RuleID": "r", "StartLine": 3}]


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="no gitleaks")
def test_scan_state_keeps_a_reachable_leak_and_drops_a_deleted_one(sync, tmp_path, monkeypatch):
    repo = mkrepo(tmp_path / "home" / "sib")
    monkeypatch.setattr(sync, "HOME", tmp_path / "home")
    monkeypatch.setattr(sync.sandbox_ssh, "allowed", lambda p: True)
    why, clean = sync.pin("repo", "sib", tmp_path / "pin1")
    assert why == ""
    git(repo, "checkout", "-qb", "lane/leak")
    fake = "ghp_" + "Zq7Lm2Xv9Rt4Kp8Wn3Bc6Yd1Hs5Fg0JaQe2U"[:36]
    (repo / "c.py").write_text(f"token = '{fake}'\n"); git(repo, "add", "c.py"); git(repo, "commit", "-qm", "leak")
    why, hit = sync.pin("repo", "sib", tmp_path / "pin2", prior_scan=clean["scan"])
    assert why and any(x.get("File") == "c.py" for x in hit["scan"]["leaks"])
    real_detail, scanned = sync.leaks_detail, []
    def spy(*a):
        out = real_detail(*a); scanned.append(list(out[1])); return out
    monkeypatch.setattr(sync, "leaks_detail", spy)
    why, kept = sync.pin("repo", "sib", tmp_path / "pin3", prior_scan=hit["scan"])
    assert why, "a still-reachable leak is a refusal without scanning its commit again"
    assert scanned and all(found == [] for found in scanned), "the covered leak commit is not scanned again"
    git(repo, "checkout", "-q", "main"); git(repo, "branch", "-qD", "lane/leak")
    why, gone = sync.pin("repo", "sib", tmp_path / "pin4", prior_scan=kept["scan"])
    assert why == "" and gone["scan"]["leaks"] == []


def test_the_sync_keeps_its_state_on_this_host_and_forgets_it_when_a_send_fails(sync, tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "gitleaks_bin", lambda: "gitleaks")
    monkeypatch.setattr(sync, "pin", lambda *a: ("", "x"))
    monkeypatch.setattr(sync, "sync_signature", lambda *a: "sig")
    monkeypatch.setattr(sync, "sync_recent", lambda *a: False)
    monkeypatch.setattr(sync, "admin", lambda *a, **k: "")
    monkeypatch.setattr(sync, "send", lambda *a: None)
    (tmp_path / "mirror.list").write_text("file c.txt\n")
    configure(monkeypatch, tmp_path, mirror_list=str(tmp_path / "mirror.list"))
    state = tmp_path / "mirror_sync.json"
    assert sync.main(state_root=tmp_path) == 0 and state.exists()
    monkeypatch.setattr(sync, "send", lambda *a: (_ for _ in ()).throw(SystemExit("send failed")))
    with pytest.raises(SystemExit): sync.main(state_root=tmp_path)
    assert not state.exists(), "the box manifest is gone, so the next tick must send again"
    with pytest.raises(SystemExit): sync.cli(["--state-root", str(tmp_path)])
    assert "send failed" in (tmp_path / "mirror_sync.failed").read_text()
    monkeypatch.setattr(sync, "send", lambda *a: None)
    assert sync.cli(["--state-root", str(tmp_path)]) == 0 and not (tmp_path / "mirror_sync.failed").exists()


def test_scan_coverage_is_host_state_not_part_of_the_box_manifest(sync, tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "gitleaks_bin", lambda: "gitleaks")
    scan = {"key": "k", "head": "h", "refs": {"main": "h"}, "leaks": []}
    monkeypatch.setattr(sync, "pin", lambda *a: ("", {"head": "h", "branch": "main", "refs": {"main": "h"}, "scan": scan.copy()}))
    monkeypatch.setattr(sync, "sync_signature", lambda *a: "sig")
    monkeypatch.setattr(sync, "sync_recent", lambda *a: False)
    monkeypatch.setattr(sync, "admin", lambda *a, **k: "")
    sent = []
    monkeypatch.setattr(sync, "send", lambda kind, rel, at, info: sent.append(info))
    (tmp_path / "mirror.list").write_text("repo sib\n")
    configure(monkeypatch, tmp_path, mirror_list=str(tmp_path / "mirror.list"))
    assert sync.main(state_root=tmp_path) == 0
    assert json.loads((tmp_path / "mirror_scan.json").read_text())["repos"]["sib"] == scan
    assert sent == [{"head": "h", "branch": "main", "refs": {"main": "h"}}]


def test_everything_not_listed_and_passing_is_removed_from_the_box(sync, tmp_path):
    root = tmp_path / "root"
    for f in ("workspace/kept/a", "workspace/dropped/a", ".config/crss/kept.json", ".config/crss/old.json"):
        (root / f).parent.mkdir(parents=True, exist_ok=True); (root / f).write_text("x")
    (root / "linked").symlink_to(tmp_path)
    subprocess.run(["python3", "-c", sync.prune_script(str(root), ["workspace/kept", ".config/crss/kept.json", "linked"])], check=True)
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink()) == [".config/crss/kept.json", "workspace/kept/a"]
    assert tmp_path.is_dir() and not (root / "workspace" / "dropped").exists()


def test_prune_script_keeps_paths_that_contain_the_placeholder_words(sync, tmp_path):
    root = tmp_path / "KEEP"
    keep = ["workspace/ROOT.txt", "it's"]
    script = sync.prune_script(str(root), keep)
    compile(script, "<prune>", "exec")
    (root / "workspace").mkdir(parents=True)
    (root / "workspace" / "ROOT.txt").write_text("keep")
    (root / "workspace" / "bad.txt").write_text("drop")
    subprocess.run(["python3", "-c", script], check=True)
    assert (root / "workspace" / "ROOT.txt").exists() and not (root / "workspace" / "bad.txt").exists()


def _tick_env(tmp_path, monkeypatch):
    home = tmp_path / "home"; repo = mkrepo(home / "sib"); (home / "c.txt").write_text("one")
    root = tmp_path / "root"; (root / "scripts" / "box").mkdir(parents=True)
    (root / "scripts" / "box" / "mirror.list").write_text("repo sib\nfile c.txt\n")
    configure(monkeypatch, tmp_path, mirror_list=str(root / "scripts" / "box" / "mirror.list"))
    (root / "ops_loop.py").write_text("")
    log = tmp_path / "sent.log"
    body = (
        "import os, pathlib, sys\n"
        "with open(os.environ['FAKE_MIRROR_LOG'], 'a') as f: f.write('run\\n')\n"
        "rc = int(os.environ.get('FAKE_MIRROR_RC', '0'))\n"
        "if rc: sys.stderr.write(os.environ.get('FAKE_MIRROR_ERR', 'boom') + '\\n')\n"
        "sys.exit(rc)\n")
    (root / "scripts" / "box" / "mirror_sync.py").write_text(body)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_MIRROR_LOG", str(log))
    monkeypatch.delenv("FAKE_MIRROR_RC", raising=False)
    import importlib.machinery, importlib.util
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    monkeypatch.setenv("FAKE_MIRROR_ROOT", str(root))
    monkeypatch.setenv("REPO_SRC", str(repo_root / "src"))
    ld = importlib.machinery.SourceFileLoader("swarm_mirror_tick_mod", str(repo_root / "src/swarm/cli.py"))
    sw = importlib.util.module_from_spec(importlib.util.spec_from_loader("swarm_mirror_tick_mod", ld))
    ld.exec_module(sw)
    sw.ROOT = root
    calls = []
    sw.load = lambda: {"tick": {}, "lanes": {}}
    sw.nudge.CRSS = shutil.which("git")   # any program that exists: the tick nudges only when a session tool is installed
    sw.cmd_land = lambda a: calls.append("land")
    sw.cmd_nudge = lambda a: calls.append("nudge")
    sw.cmd_status = lambda a: calls.append("status")
    return sw, calls, home, repo, log


SRUN = ('while [ $# -gt 0 ]; do case "$1" in --user|--quiet) shift;; --unit|-p|--property) shift 2;; --) shift; break;; -*) shift;; *) break;; esac; done\n'
        '"$@"\nrc=$?\ncase $rc in 0|2) python3 -c \'import os,pathlib,sys;sys.path.insert(0,os.environ["REPO_SRC"]);from swarm.boxes import mirror;root=pathlib.Path(os.environ["FAKE_MIRROR_ROOT"]);mirror.sync_record(root/"mirror_sync.json",mirror.sync_signature(root/"scripts"/"box"/"mirror.list",pathlib.Path.home()))\'\n;; esac\nexit 0\n')


def test_tick_syncs_only_when_a_listed_branch_or_file_changes(tmp_path, monkeypatch, fake_bin):
    import argparse
    fake_bin.add("systemd-run", SRUN)
    monkeypatch.setattr(mirror, "COOLDOWN_S", 0)
    sw, calls, home, repo, log = _tick_env(tmp_path, monkeypatch)
    sw.cmd_tick(argparse.Namespace())
    assert calls == ["land", "nudge", "status"], calls
    assert log.read_text().splitlines() == ["run"]
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run"], "unchanged entries are not sent again"
    git(repo, "branch", "lane/new")
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run", "run"], "a new branch triggers a send"
    (home / "c.txt").write_text("two")
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run", "run", "run"], "a changed listed file triggers a send"


def test_a_failed_tick_sync_logs_one_line_and_still_finishes_the_tick(tmp_path, monkeypatch, fake_bin):
    import argparse
    fake_bin.add("systemd-run", SRUN)
    monkeypatch.setattr(mirror, "COOLDOWN_S", 0)
    sw, calls, home, repo, log = _tick_env(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_MIRROR_RC", "1")
    monkeypatch.setenv("FAKE_MIRROR_ERR", "box refused sib\nsecond line")
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run"]
    assert calls == ["land", "nudge", "status"], "the tick continues past a mirror failure"
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run", "run"], "a failure is not recorded as a successful send"
    monkeypatch.delenv("FAKE_MIRROR_RC")
    sw.cmd_tick(argparse.Namespace())
    sw.cmd_tick(argparse.Namespace())
    assert log.read_text().splitlines() == ["run", "run", "run"], "a successful retry is recorded"


def test_a_second_sync_does_not_overlap_a_running_one(tmp_path, monkeypatch):
    import argparse
    from swarm.boxes import mirror
    sw, calls, home, repo, log = _tick_env(tmp_path, monkeypatch)
    with mirror.sync_lock(sw.ROOT) as got:
        assert got
        sw.cmd_tick(argparse.Namespace())
        assert not log.exists(), "a held lock makes the tick skip the overlapping sync"
        assert calls == ["land", "nudge", "status"]
        with mirror.sync_lock(sw.ROOT) as again:
            assert not again


def write(root, rec):
    root.mkdir(parents=True, exist_ok=True)
    (root / "mirror.json").write_text(json.dumps(rec))


def test_failed_mirror_keeps_the_last_good_public_sync(tmp_path):
    root = tmp_path / "swarm"
    sha = "0123456789abcdef0123456789abcdef01234567"
    write(root, {"error": "push rejected", "public_sha": sha, "synced_at": "2026-12-26T10:00:00Z",
                 "main_sha": "ffffffffffffffffffffffffffffffffffffffff"})
    now = dt.datetime.fromisoformat("2026-12-26T10:05:00+00:00").timestamp()
    line = core_mirror.line(root, now=now)
    assert line == "public mirror FAILED push rejected; public 0123456789 synced 5m ago"


def test_failed_mirror_never_synced(tmp_path):
    root = tmp_path / "swarm"
    write(root, {"error": "no route to host", "public_sha": "0123456789abcdef0123456789abcdef01234567"})
    assert core_mirror.line(root, now=1e9) == "public mirror FAILED no route to host; never synced"


def test_no_recorded_commit_is_not_shown_as_up_to_date(tmp_path):
    # The checkout has commits, so an empty left side of the range would count and print 0.
    subprocess.run(["git", "init", "-q", "-b", "main", tmp_path], check=True)
    subprocess.run(["git", "-C", tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    write(tmp_path, {"main_sha": "", "synced_at": "2026-12-26T10:00:00Z"})
    assert core_mirror.line(tmp_path, now=1e9).endswith("main ? commits ahead")


def test_the_last_manifest_stands_when_the_box_is_full_or_re_read(world, monkeypatch):
    """A busy box or a manifest re-read is not a box without the mirror: only a read manifest that is empty is empty."""
    import threading, time
    from swarm.boxes import ssh as sandbox_ssh
    home, repo, m = world
    monkeypatch.setattr(mirror, "_manifest_read", {}, raising=False)
    monkeypatch.setattr(mirror, "_manifest_epoch", 0, raising=False)
    monkeypatch.setattr(sandbox_ssh, "_logins", {})
    monkeypatch.setattr(sandbox_ssh, "_ssh_base", lambda user=None: ["ssh", "fake"])
    monkeypatch.setattr(sandbox_ssh, "available", lambda: False)   # the box is full or has no load reading yet
    full, ok = types.SimpleNamespace(returncode=0, stdout=json.dumps(m).encode(), stderr=b""), None
    gate, started, block = threading.Event(), threading.Event(), [False]
    def ssh_read(*a, **k):
        if block[0]:
            started.set(); gate.wait(2)
        return full
    monkeypatch.setattr(sandbox_ssh, "_ssh", ssh_read)
    def wait():
        for _ in range(100):
            if all(until != float("inf") for until, _ in sandbox_ssh._logins.values()):
                if sandbox_ssh._logins: return
            time.sleep(0.01)
    assert mirror.manifest(sandbox_ssh) == {} or wait() is None
    wait()
    assert mirror.manifest(sandbox_ssh) == m, "a full box still holds the last manifest it read"
    for k, (_, v) in list(sandbox_ssh._logins.items()): sandbox_ssh._logins[k] = (0, v)
    block[0] = True
    assert mirror.manifest(sandbox_ssh) == m, "the last manifest stands while an expired one is re-read"
    assert started.wait(1)
    gate.set(); wait()
    # a manifest read as empty stays empty, even though an earlier read held repos
    monkeypatch.setattr(mirror, "_manifest_read", {}, raising=False)
    monkeypatch.setattr(sandbox_ssh, "_logins", {})
    block[0] = False
    monkeypatch.setattr(sandbox_ssh, "_ssh", lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=b"", stderr=b""))
    mirror.manifest(sandbox_ssh); wait()
    assert mirror.manifest(sandbox_ssh) == {}, "an empty manifest read stays empty"


def test_a_listed_file_on_the_box_deny_list_is_refused(sync, tmp_path, monkeypatch):
    configure(monkeypatch, tmp_path, deny=["secrets"])
    home = tmp_path / "home"; (home / "secrets").mkdir(parents=True)
    (home / "secrets" / "notes.txt").write_text("hello\n")
    monkeypatch.setattr(sync, "HOME", home)
    monkeypatch.setattr(sync, "leaks", lambda *a: "")
    why, info = sync.pin("file", "secrets/notes.txt", tmp_path / "pin")
    assert why and info is None and not (tmp_path / "pin").exists()


def test_mirror_admin_commands_quote_the_root_and_manifest_content(sync, tmp_path, monkeypatch):
    injected = tmp_path / "INJECTED"
    evil_root = f"{tmp_path / 'mirror'};touch {injected};#"
    listed = tmp_path / "mirror.list"
    listed.write_text("file MIRROR_EOF\nfile x; touch " + str(tmp_path / "INJECTED2") + "\n")
    configure(monkeypatch, tmp_path, mirror=evil_root, mirror_list=str(listed))
    monkeypatch.setattr(sync, "gitleaks_bin", lambda: "gitleaks")
    monkeypatch.setattr(sync, "pin", lambda kind, rel, at, clean=None, prior_scan=None: ("", {"head": "h"}))
    monkeypatch.setattr(sync, "send", lambda *a: None)
    monkeypatch.setattr(sync, "sync_signature", lambda *a: "sig")
    monkeypatch.setattr(sync, "sync_recent", lambda *a: False)
    def admin(script, **k):
        r = subprocess.run(["bash", "-s"], input="set -eu; umask 022\n" + script, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout
    monkeypatch.setattr(sync, "admin", admin)
    assert sync.main(state_root=tmp_path) == 0
    assert not injected.exists() and not (tmp_path / "INJECTED2").exists()
    assert (pathlib.Path(evil_root) / "MANIFEST.json").exists()
