"""A claim scan reads little under the start lock: one brief walk for all lanes, and a sandbox pass skips what it cannot take."""
import os
import time

from conftest import lane, mkrepo


def queued(st, name, repo, body="Fix a.txt and commit.\n"):
    f = st.root / "queue" / f"{name}.md"
    f.write_text(f"cwd: {repo}\nlane: any\n{body}")
    os.utime(f, (time.time() - 60,) * 2)


def test_the_file_walk_of_a_brief_runs_once_for_all_lanes(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a"), "b": lane(model="f/b", gateway="b")})
    r = st.load("run")
    from swarm.boxes import pins
    repo = mkrepo(tmp_path / "repo")
    walks, walk = [], pins._paths_uncached
    monkeypatch.setattr(pins, "_paths_uncached", lambda *a: walks.append(1) or walk(*a))
    task = {"id": "fix-walk", "cwd": str(repo), "brief": "Fix a.txt and commit.\n", "opts": {}}
    for name in ("a", "b"):
        assert pins.host_pin(task, None, None, name) is None
    assert len(walks) == 1


def test_a_sandbox_pass_of_a_lane_without_delivery_skips_plain_briefs(swarm_stack, tmp_path, monkeypatch):
    st = swarm_stack({"a": lane(model="f/a", gateway="a")})
    r = st.load("run")
    queued(st, "fix-plain", mkrepo(tmp_path / "repo"))
    monkeypatch.setattr(r, "host_hold", lambda *a, **k: False)
    monkeypatch.setattr(r._offload, "host_hold", lambda *a, **k: False)
    asked = []
    from swarm.core import claim
    retarget = claim.rv_retarget
    monkeypatch.setattr(claim, "rv_retarget", lambda *a: asked.append(a[0]) or retarget(*a))
    assert r.take("a", True) is None and not asked
    assert r.take("a")["id"] == "fix-plain" and asked
