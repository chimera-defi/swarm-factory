"""FX-973 hostpin false positives: mention-only paths and words, a repo the mirror holds branch-for-branch, and read-only scans."""
import pathlib, subprocess, sys

import pytest

from swarm.boxes import mirror, pins


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(swarm_stack, tmp_path, monkeypatch):
    home = tmp_path / "home"; r_dir = home / "repo"; r_dir.mkdir(parents=True); monkeypatch.setenv("HOME", str(home))
    st = swarm_stack({})
    run_mod = st.load("run")
    pins.configure(run_mod)
    git(r_dir, "init", "-q", "-b", "main"); (r_dir / "f").write_text("x"); git(r_dir, "add", "f"); git(r_dir, "commit", "-qm", "i")
    return r_dir, run_mod


def host(run, tid, cwd, body, opts=None):
    r = run.host_only_reason(tid, opts or {}, str(cwd), body)
    return None if r is None else r["kind"]


def test_a_read_prohibition_does_not_pin_a_host_path(repo):
    r_dir, run = repo
    assert host(run, "fix-1", r_dir, "Do not read /etc/hosts; fix f.\n") is None
    assert host(run, "fix-1", r_dir, "Read /etc/hosts; fix f.\n") is None, "/etc is on every box: a read mention is not a pin"
    assert host(run, "fix-1", r_dir, "Do not read /usr/bin/env; fix f.\n") is None


def test_a_path_only_mentioned_incidentally_does_not_pin_a_read_only_scan(repo):
    r_dir, run = repo
    assert host(run, "rv-1", r_dir, "Review f; see also ~/other-repo.\n") is None, "an incidental home path mention is no need"
    assert host(run, "rv-1", r_dir, "Review f; Write ~/reports/rv.md.\n") == "writes a host path", "a read-only review's written report stays on the host"
    assert host(run, "rv-1", r_dir, "Review f; Read ~/secrets/k.md.\n") in ("writes a host path", "brief names host path"), "a read need of a host path stays on the host"
    (pathlib.Path.home() / "secrets").mkdir(exist_ok=True)
    (pathlib.Path.home() / "secrets" / "k.md").write_text("s")
    assert host(run, "rv-1", r_dir, "Review f; read ~/secrets/k.md fully.\n") in ("writes a host path", "brief names host path"), "an existing secret the scan reads stays pinned"
    assert host(run, "rv-1", r_dir, "Review f; Do not read ~/secrets/k.md.\n") is None, "a read prohibition unpins even a secret"


def test_a_ref_reading_scan_unpins_when_the_mirror_holds_every_branch(repo, monkeypatch):
    r_dir, run = repo
    pf = sys.modules.get("swarm.boxes.pins") or pins
    mf = sys.modules.get("swarm.boxes.mirror") or mirror
    home = r_dir.parent
    sha = git(r_dir, "rev-parse", "HEAD")
    rel = str(r_dir.relative_to(home))

    def fake_git(top, *a, **k):
        if "refs/heads" in a: return f"{sha} main\n"
        return ""
    monkeypatch.setattr(mf, "manifest", lambda ssh: {"repos": {rel: {"head": sha, "refs": {"main": sha}}}})
    monkeypatch.setattr(run, "git", fake_git)
    assert host(run, "hunt-refs-20261231", r_dir, "Run git for-each-ref and report.\n") is None
    assert host(run, "fix-1", r_dir, "Run git for-each-ref and report.\n") == "brief reads all refs", "a build brief keeps the ref pin"
    git(r_dir, "tag", "v1")

    def fake_tag(top, *a, **k):
        if "refs/heads" in a: return f"{sha} main\n"
        if "refs/tags" in a: return "refs/tags/v1\n"
        return ""
    monkeypatch.setattr(run, "git", fake_tag)
    assert host(run, "hunt-tags-20261231", r_dir, "Run git for-each-ref and report.\n") == "brief reads all refs", "tags the mirror does not hold keep the pin"
    monkeypatch.setattr(run, "git", fake_git)
    assert host(run, "hunt-refs-20261231", r_dir, "git stash list check.\n") == "brief reads all refs", "stash reads keep the pin"
