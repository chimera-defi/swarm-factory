"""sandbox() GitHub origin path: matched public owned repo, throwaway branch cleanup, and 501 edit fallback."""
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.boxes import hamster


def _run(args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, f"{args}: {r.stderr or r.stdout}"
    return r.stdout.strip()


def _worktree(tmp_path, slug="Owner/Repo"):
    bare = tmp_path / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "main", str(bare)])
    wt = tmp_path / "wt"
    _run(["git", "init", "-q", "-b", "main", str(wt)])
    (wt / "a.txt").write_text("base\n")
    _run(["git", "-C", str(wt), "add", "a.txt"])
    _run(["git", "-C", str(wt), "commit", "-qm", "base"])
    url = f"https://github.com/{slug}.git"
    _run(["git", "-C", str(wt), "remote", "add", "origin", url])
    _run(["git", "-C", str(wt), "config", f"url.{bare.as_posix()}.insteadOf", url])
    _run(["git", "-C", str(wt), "push", "-q", url, "main:refs/heads/main"])
    return wt, bare, url


def _make_call(tmp_path, bare, mode="ok", our_git=None):
    calls, seen = [], {}

    def commit_on(branch):
        clone = tmp_path / "producer"
        if not clone.exists():
            _run(["git", "clone", "-q", str(bare), str(clone)])
        _run(["git", "-C", str(clone), "fetch", "-q", "origin", branch])
        _run(["git", "-C", str(clone), "checkout", "-q", "-B", branch, f"origin/{branch}"])
        (clone / "agent.txt").write_text("agent change\n")
        _run(["git", "-C", str(clone), "add", "agent.txt"])
        _run(["git", "-C", str(clone), "commit", "-qm", "agent"])
        _run(["git", "-C", str(clone), "push", "-q", "origin", branch])

    def call(tool, args, *a):
        calls.append((tool, args))
        path = args.get("path", "")
        if tool == "read":
            if path == "source":
                return {"githubConnected": True, "repositories": [
                    {"fullName": "Owner/Repo", "repositoryId": "r1", "cloneUrl": "https://github.com/Owner/Repo.git"}]}
            if path.startswith("discovery/"):
                if mode == "poll":
                    commit_on(seen["branch"])
                    return {"status": "completed", "invocationId": path.split("/")[-1], "result": {"text": "agent done"}}
                raise AssertionError(path)
            if path.startswith("threads/"):
                return {"status": "failed"} if mode == "fail" else {"status": "completed", "sourceChange": {"branch": seen.get("branch")}}
            raise AssertionError(path)
        if tool == "create":
            if path.startswith("source/our-git/repositories"):
                if our_git:
                    raise SystemExit(our_git)
                return {"repository": {"fullName": "swarm-x", "cloneUrl": str(bare)}}
            if path.startswith("discovery?"):
                body = args["body"]
                if "You have no repo access" in body:
                    return {"status": "completed", "invocationId": "i2", "result": {"text": "@@FILE a.txt\n@@FIND\nbase\n@@WITH\nedited\n@@END\nDONE\n"}}
                if mode == "discovery_fail":
                    raise SystemExit("hamster: HTTP 500 on create: boom")
                m = re.search(r"Branch: (\S+)", body)
                if m:
                    seen["branch"] = m.group(1)
                    if mode == "ok":
                        commit_on(m.group(1))
                if mode == "poll":
                    return {"status": "working", "invocationId": "i1", "startedThreads": [{"threadId": "t1"}]}
                return {"status": "completed", "invocationId": "i1", "startedThreads": [{"threadId": "t1"}], "result": {"text": "agent done"}}
            raise AssertionError(path)
        if tool == "update":
            return {}
        raise AssertionError(tool)

    return call, calls


def _delivery_prompt(calls):
    body, = [args["body"] for tool, args in calls if tool == "create" and args["path"].startswith("discovery?")]
    assert "start exactly one delivery thread" in body
    return body


def _swarm_branches(bare):
    out = _run(["git", "-C", str(bare), "for-each-ref", "--format=%(refname:short)", "refs/heads"])
    return [b for b in out.splitlines() if b.startswith("swarm-")]


def test_matched_public_origin_uses_github_skip_our_git_and_cleans_branch(tmp_path, monkeypatch):
    wt, bare, _ = _worktree(tmp_path)
    call, calls = _make_call(tmp_path, bare)
    monkeypatch.setattr(hamster, "_repo_public", lambda full: True)
    monkeypatch.setattr(hamster._config, "unowned", lambda: set())
    brief = (f"Fix {wt}/a.txt\nYou are in a fresh git worktree of /host/project on branch lane/test-swarm; "
             "work and commit here. Do not merge or push unless the brief says so. Check git log first.\n"
             f"Report in {wt}/reports/result.md")
    rc, text = hamster.sandbox(call, brief, limit=30, pause=0, cwd=str(wt))
    assert rc == 0, text
    body = _delivery_prompt(calls)
    assert "Repository: Owner/Repo (https://github.com/Owner/Repo.git)" in body
    branch = re.search(r"Branch: (swarm-\S+)", body).group(1)
    assert f"push branch {branch}" in body
    assert all(x not in body for x in (str(wt), "/host/project", "lane/test-swarm", "Do not merge or push"))
    assert "Fix ./a.txt" in body and "Check git log first." in body and "Report in ./reports/result.md" in body
    assert not [c for c in calls if c[0] == "create" and c[1]["path"].startswith("source/our-git/")]
    assert (wt / "agent.txt").read_text() == "agent change\n"
    assert _swarm_branches(bare) == []


def test_no_match_falls_back_to_our_git(tmp_path, monkeypatch):
    wt, bare, _ = _worktree(tmp_path, "Other/Repo")
    call, calls = _make_call(tmp_path, bare)
    monkeypatch.setattr(hamster, "_repo_public", lambda full: True)
    monkeypatch.setattr(hamster._config, "unowned", lambda: set())
    rc, text = hamster.sandbox(call, "Fix a.txt", limit=30, pause=0, cwd=str(wt))
    assert rc == 0, text
    body = _delivery_prompt(calls)
    assert "Repository: swarm-x" in body
    assert "Branch: main" in body and "push branch main" in body and "Fix a.txt" in body
    assert [c for c in calls if c[0] == "create" and c[1]["path"].startswith("source/our-git/")]


def test_non_public_origin_treated_as_no_match(tmp_path, monkeypatch):
    wt, bare, _ = _worktree(tmp_path)
    call, calls = _make_call(tmp_path, bare)
    monkeypatch.setattr(hamster, "_repo_public", lambda full: False)
    monkeypatch.setattr(hamster._config, "unowned", lambda: set())
    rc, text = hamster.sandbox(call, "Fix a.txt", limit=30, pause=0, cwd=str(wt))
    assert rc == 0, text
    assert [c for c in calls if c[0] == "create" and c[1]["path"].startswith("source/our-git/")]


def test_unowned_repo_treated_as_no_match(tmp_path, monkeypatch):
    wt, bare, _ = _worktree(tmp_path)
    call, calls = _make_call(tmp_path, bare)
    monkeypatch.setattr(hamster, "_repo_public", lambda full: True)
    monkeypatch.setattr(hamster._config, "unowned", lambda: {"Repo"})
    rc, text = hamster.sandbox(call, "Fix a.txt", limit=30, pause=0, cwd=str(wt))
    assert rc == 0, text
    assert [c for c in calls if c[0] == "create" and c[1]["path"].startswith("source/our-git/")]


@pytest.mark.parametrize("error", [
    'hamster: HTTP 501 on create: {"error":"not_configured"}',
    'hamster: create failed: {"error":{"code":"not_configured","status":501,"message":"Our Git is not available on this installation, so Hamster cannot create a repository there. Ask an installation administrator to set it up.","retryable":false,"recovery":"Retrying will not help: an operator has to set this up on the installation. Tell the person once what the message says, and continue with the setup steps that remain."}}',
], ids=["http", "mcp"])
def test_our_git_501_falls_back_to_edit_and_commits(tmp_path, monkeypatch, capsys, error):
    wt, bare, _ = _worktree(tmp_path, "Other/Repo")
    call, calls = _make_call(tmp_path, bare, our_git=error)
    monkeypatch.setattr(hamster, "_repo_public", lambda full: True)
    monkeypatch.setattr(hamster._config, "unowned", lambda: set())
    base = _run(["git", "-C", str(wt), "rev-parse", "HEAD"])
    rc, text = hamster.sandbox(call, "Fix a.txt", limit=30, pause=0, cwd=str(wt))
    assert rc == 0, text
    assert (wt / "a.txt").read_text() == "edited\n"
    assert _run(["git", "-C", str(wt), "rev-parse", "HEAD"]) != base
    out = capsys.readouterr().out
    assert "501" in out and "not_configured" in out and "edit" in out and len([l for l in out.splitlines() if l.strip()]) == 1


def test_our_git_fallback_requires_both_code_and_status():
    assert not hamster._our_git_unavailable('hamster: create failed: {"error":{"code":"not_configured","status":500}}')
    assert not hamster._our_git_unavailable('hamster: create failed: {"error":{"code":"other","status":501}}')


def test_throwaway_branch_removed_after_success_and_failures(tmp_path, monkeypatch):
    for mode in ("ok", "poll", "fail", "discovery_fail"):
        case = tmp_path / mode
        case.mkdir()
        wt, bare, _ = _worktree(case)
        call, _ = _make_call(case, bare, mode=mode)
        monkeypatch.setattr(hamster, "_repo_public", lambda full: True)
        monkeypatch.setattr(hamster._config, "unowned", lambda: set())
        rc, text = hamster.sandbox(call, "Fix a.txt", limit=30, pause=0, cwd=str(wt))
        assert (rc == 0) == (mode in ("ok", "poll")), text
        assert _swarm_branches(bare) == [], mode
