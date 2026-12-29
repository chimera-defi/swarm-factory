"""A brief pinned to lane subq (keep_pins always) must run on subq, not on another lane, box or host."""
import os
import time

from conftest import commit, git, lane, mkrepo


def _stack(swarm_stack, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    st = swarm_stack({
        "subq": lane(tool="subq", model=None, gateway="subq", privacy="public", cap=1, only="rv", keep_pins="always"),
        "prime": lane(model="test/prime", gateway="prime", cap=1),
    }, repos=repos)
    r = st.load("run")
    return st, r


def test_pinned_subq_rv_sandbox_brief_stays_on_subq(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda lane=None: True)
    monkeypatch.setattr(r, "box_available", lambda: True)
    repo = mkrepo(tmp_path / "pub")
    base = git(repo, "rev-parse", "HEAD").strip()
    sha = commit(repo, "change", time.time())
    f = st.root / "queue" / "rv-subq-delegate-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\nwhere: sandbox\nrun: boxrun . true\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned sandbox review"
    import swarm.core.claim as _c
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-delegate-1229", "the pinned lane takes it (host when the box cannot)"


def test_pinned_subq_sandbox_brief_runs_on_host_when_box_cannot_take_it(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "box_available", lambda: False)
    monkeypatch.setattr(r, "sandbox_once", lambda *a, **k: (_ for _ in ()).throw(AssertionError("box must not run a blocked lane")))
    repo = mkrepo(tmp_path / "pub")
    base = git(repo, "rev-parse", "HEAD").strip()
    commit(repo, "change", time.time())
    tree = (str(repo), str(repo), "main", base)
    f = st.root / "queue" / "rv-subq-delegate-skill-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\nwhere: sandbox\nrun: boxrun . true\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned sandbox review"
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-delegate-skill-1229", "the pinned lane takes it"
    assert "no box support" in r.box_block_reason("subq")
    assert r.sandbox_run("subq", task, tree, str(repo)) is None, "a lane that cannot use a box runs the pinned brief on host"


def test_pinned_subq_rv_host_brief_stays_on_subq(swarm_stack, monkeypatch, tmp_path):
    st, r = _stack(swarm_stack, tmp_path)
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda lane=None: True)
    repo = mkrepo(tmp_path / "pub")
    base = git(repo, "rev-parse", "HEAD").strip()
    sha = commit(repo, "change", time.time())
    f = st.root / "queue" / "rv-rows-verify-subq-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\ncommits {base[:12]}..HEAD\nReview the rows.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("prime") is None, "keep_pins always: another lane must not take the pinned review"
    task = r.take("subq")
    assert task and task["id"] == "rv-rows-verify-subq-1229", "the pinned lane takes it"


def test_pinned_subq_review_stays_off_another_subq_lane(swarm_stack, monkeypatch, tmp_path):
    repos = {"workspace": str(tmp_path / "workspace"), "public": [str(tmp_path / "pub")],
             "safe": [], "private": [], "shared_dirs": []}
    st = swarm_stack({
        "subq": lane(tool="subq", model="test/subq", gateway="subq", privacy="public", cap=1, only="rv", keep_pins="always"),
        "subq2": lane(tool="subq", model="test/subq2", gateway="subq2", privacy="public", cap=1, only="rv"),
    }, repos=repos)
    r = st.load("run")
    monkeypatch.setattr(r, "host_hold", lambda l: False)
    monkeypatch.setattr(r, "host_full", lambda: False)
    monkeypatch.setattr(r, "draining", lambda root=None: "")
    monkeypatch.setattr(r, "devin_ok", lambda lane=None: True)
    repo = mkrepo(tmp_path / "pub")
    base = git(repo, "rev-parse", "HEAD").strip()
    commit(repo, "change", time.time())
    f = st.root / "queue" / "rv-subq-delegate-1229.md"
    f.write_text(f"cwd: {repo}\nlane: subq\ncommits {base[:12]}..HEAD\nReview the branch.\n")
    os.utime(f, (time.time() - 60,) * 2)
    assert r.take("subq2") is None, "keep_pins always: another subq lane must not take the pinned review"
    task = r.take("subq")
    assert task and task["id"] == "rv-subq-delegate-1229", "the pinned lane takes it"
