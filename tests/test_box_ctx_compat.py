"""BoxContext plumbing keeps the job's old box arguments: env only to providers that take it, no invented branches."""
import contextlib
import pytest
from conftest import lane, mkrepo


def _box_stack(swarm_stack, tmp_path, monkeypatch, branch_tree=True):
    st = swarm_stack({"plain": lane()}, agent37={"pool_max": 1}, sandbox={"provider": ["devin"], "run_timeout_s": 60, "host_repo": "x/y"})
    from swarm.app import runner
    run = runner()
    from swarm.boxes import offload, job
    repo = mkrepo(tmp_path / "repo")
    seen = {}

    class FakeBox:
        def drs(self, *a, **k): return 0, ""
        def put(self, *a, **k): return True
        def get(self, *a, **k): return b""

    class Prov:
        name = "devin"; ENV = False; delete = None; OFFLOAD = True; PRIVATE = True; FLAT = False; KEY_ENV = False
        SURVIVES_RESTART = False
        backend = FakeBox()
        def take(self): return True
        def give(self): pass
        def resume_take(self): return False
        def slot_free(self): return True
        @contextlib.contextmanager
        def open(self, box): yield "did1"

    monkeypatch.setattr(offload.providers, "load", lambda *a, **k: ({"devin": Prov()}, {}))
    monkeypatch.setattr(offload, "devin_ok", lambda *a, **k: True)
    monkeypatch.setattr(offload, "box_block_reason", lambda *a, **k: "")
    monkeypatch.setattr(offload, "box_available", lambda *a, **k: True)
    monkeypatch.setattr(offload, "agent37_open", lambda *a, **k: False)
    monkeypatch.setattr(offload, "ssh_open", lambda *a, **k: False)
    monkeypatch.setattr(offload, "_sandbox_order", lambda *a, **k: [Prov()])
    monkeypatch.setattr(offload, "_sandbox_collect", lambda *a, **k: "done")
    monkeypatch.setattr(job, "prepare", lambda *a, **k: {"snap": type("S", (), {"cleanup": lambda s: None})()})
    return st, repo, offload, job, seen


def test_offload_ctx_env_respects_provider_env(swarm_stack, tmp_path, monkeypatch):
    st, repo, offload, job, seen = _box_stack(swarm_stack, tmp_path, monkeypatch)
    monkeypatch.setattr(job, "run_job", lambda *a, **k: seen.setdefault("ctx", k.get("ctx")) and (0, "ok\n", b"", b"") or (0, "ok\n", b"", b""))
    task = {"id": "e1", "cwd": str(repo), "brief": "x\n", "opts": {"run": "true", "where": "sandbox", "env": {"TOKEN": "secret"}}}
    offload.sandbox_once("plain", task, (str(repo), str(repo), "lane/job-swarm", "HEAD"), st.root / "out" / "e1.log", False, timeout=60, branches=())
    assert seen["ctx"] is not None and dict(seen["ctx"].env) == {}, "env reached an ENV=False provider"


def test_offload_ctx_branch_does_not_invent_branches(swarm_stack, tmp_path, monkeypatch):
    st, repo, offload, job, seen = _box_stack(swarm_stack, tmp_path, monkeypatch)
    monkeypatch.setattr(job, "_boot", lambda *a, **k: (seen.setdefault("branches", a[7]), {}))
    monkeypatch.setattr(job, "_run_box_job", lambda *a, **k: (0, "", b"", b"", None))
    task = {"id": "e1", "cwd": str(repo), "brief": "x\n", "opts": {"run": "true", "where": "sandbox"}}
    offload.sandbox_once("plain", task, (str(repo), str(repo), "lane/job-swarm", "HEAD"), st.root / "out" / "e1.log", False, timeout=60, branches=())
    assert seen["branches"] == (), f"branches invented from ctx.branch: {seen['branches']}"
