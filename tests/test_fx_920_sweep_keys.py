"""ASKS 920: standing_fill built kind:repo due keys from repos.public/safe/private as written, so an absolute-path entry
(/srv/ws/repo-b) never matched fill.py's basename-based fill id (hunt-repo-b) and was refused as due forever."""
from swarm.core import queue


def test_absolute_repo_paths_yield_the_basename_fill_uses_in_its_due_key():
    R = {"repos": {"public": ["repo-a", "/srv/ws/repo-b/"], "safe": ["/srv/s/repo-c"],
                   "private": ["/srv/repo-d"], "extra_private": ["/x/extra"], "unowned": ["extra"]}}
    assert queue.sweep_repos(R) == ["repo-a", "repo-b", "repo-c", "repo-d"]
