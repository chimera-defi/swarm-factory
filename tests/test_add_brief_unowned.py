from types import SimpleNamespace

from swarm.core import queue


def test_add_brief_refuses_unowned_cwd_except_reviews():
    added = []
    R = {"repos": {"unowned": ["old"]}}
    env = SimpleNamespace(DRY=False, sw=SimpleNamespace(load=lambda: R), routing=SimpleNamespace(redact=lambda t, r: t),
                          swarm=lambda *a: (added.append(a[1].rsplit("/", 1)[-1][:-3]) or 0, ""), _queued=[])
    for bid, cwd, want in [("fx-a", "/w/old", False), ("fx-b", "/w/old/sub/", False), ("fx-c", "/w/new", True),
                           ("fx-d", "/w/older", True), ("rv-e", "/w/old", True), ("rv2-f", "/w/old", True)]:
        assert queue.add_brief(bid, f"cwd: {cwd}\nlane: any\ntask\n", env=env) is want, bid
    assert queue.add_brief("fx-crlf", "cwd: /w/old\r\nlane: any\r\ntask\r\n", env=env) is False
    assert added == env._queued == ["fx-c", "fx-d", "rv-e", "rv2-f"]
