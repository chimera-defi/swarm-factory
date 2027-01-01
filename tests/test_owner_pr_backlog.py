# merged from test_owner_pr_backlog_1231.py
"""Owner-PR backlog audit 12-31: path-mapped owners are told and nudge classifies tested branches by the landing rules."""
import json, time

from conftest import commit, git, mkrepo
from swarm.core import notify
from swarm.commands import context


def test_nudge_tells_an_owner_listed_by_repo_path(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "OWNER", {"ann": [str(tmp_path / "work" / "repo")]})
    monkeypatch.setattr(notify, "BASE_OWNERS", {"ann"})
    monkeypatch.setattr(notify, "DESK", {})
    monkeypatch.setattr(notify, "FALLBACK", "nobody")
    monkeypatch.setattr(notify, "crss_live", lambda *a, **k: ({"ann"}, [{"name": "ann"}]))
    monkeypatch.setattr(notify, "wake_failures", lambda *a: None)
    clock, sent = [1_800_000_000.0], []
    ctx = notify.NudgeCtx(root=tmp_path, crss="", now=lambda: clock[0],
                          rows_fn=lambda: [["repo", "lane/x-swarm", "1", "land", "none", "READY", ""]],
                          status_rows_fn=list, row_stamp=None, brief_owner=None, resolve_recipient=None,
                          send_fn=lambda to, msg: sent.append(to) or True, held_fn=set, tested_prs_fn=dict,
                          is_automated=None, seen_file=None, base_of=None, pending_bases=None)
    notify.nudge_main(ctx)
    clock[0] += 25 * 3600
    notify.nudge_main(ctx)
    assert sent == ["ann"], sent
    assert "lane/x-swarm" in (tmp_path / "DIGEST" / "ann.md").read_text()


def test_failed_job_owner_matches_a_repo_listed_by_path(tmp_path, monkeypatch):
    monkeypatch.setattr(notify, "OWNER", {"ann": [str(tmp_path / "work" / "repo")]})
    assert notify.owner_for_job("j", "cwd: /elsewhere/repo\n", lambda *a: "unknown") == "ann"


def _pr_setup(tmp_path, monkeypatch, *, local_auto, review_header, remote):
    repo = mkrepo(tmp_path / "repo")
    if remote:
        git(repo, "remote", "add", "origin", "https://github.com/someone/else.git")
    git(repo, "checkout", "-qb", "lane/w-swarm")
    (repo / "w.txt").write_text("w\n")
    git(repo, "add", "w.txt")
    git(repo, "commit", "-qm", "work w")
    git(repo, "checkout", "-q", "main")
    root = tmp_path / "swarm"
    (root / "done").mkdir(parents=True)
    (root / "done" / "w.md").write_text(f"cwd: {repo}\n" + (f"review: {review_header}\n" if review_header else "") + "Build.\n")
    tip = git(repo, "rev-parse", "lane/w-swarm").strip()
    (root / "train.json").write_text(json.dumps({
        "auto_repos": [],
        "branches": {"lane/w-swarm": {"state": "tested", "repo": str(repo), "src": tip, "tid": "w", "candidate": "lane/w-swarm", "base": "main"}},
    }))
    landing = {"local_auto": [str(tmp_path)] if local_auto else []}
    monkeypatch.setattr(context._config, "load", lambda *a, **k: {"landing": landing})
    monkeypatch.setattr(context._branch, "_tested_verdicts", lambda root, branch, v: [])
    monkeypatch.setattr(context._branch, "_tested_tids", lambda branch, v: ["w"])
    monkeypatch.setattr(context._branch, "_dropped", lambda root: set())
    return root


def test_tested_local_auto_branch_without_remote_is_not_an_owner_pr(tmp_path, monkeypatch):
    root = _pr_setup(tmp_path, monkeypatch, local_auto=True, review_header="none", remote=False)
    assert context._tested_owner_pr(root) == {}


def test_tested_branch_without_a_review_header_is_an_owner_pr(tmp_path, monkeypatch):
    root = _pr_setup(tmp_path, monkeypatch, local_auto=False, review_header="", remote=True)
    rows = context._tested_owner_pr(root)
    assert "lane/w-swarm" in rows and rows["lane/w-swarm"][0][5] == "READY", rows
