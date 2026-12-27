"""Typed context foundation: protocols, frozen contexts and the legacy runner adapter."""
import ast
import pathlib
import types

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "swarm" / "core" / "contexts.py"


class FakeRouting:
    def load(self, *a, **k):
        return {}

    def lane(self, name):
        return {"id": name}


class FakeBox:
    def prepare(self, *a, **k):
        return "prepared"

    def run_job(self, *a, **k):
        return 0

    def cleanup(self, *a, **k):
        return None


class FakeHistory:
    def rows(self, path, since=None):
        return []

    def append(self, *a, **k):
        return "row"


class FakeTelemetry:
    def record(self, event):
        return event

    def query(self, view, *a, **k):
        return []


class FakeProof:
    def landed(self, repo, ref):
        return True

    def record(self, *a, **k):
        return None


class FakeRebase:
    def restack(self, repo, branch):
        return branch


class FakeNotify:
    def send(self, *a, **k):
        return None

    def post_bus(self, *a, **k):
        return None


class FakeExec:
    def run(self, cmd, *a, **k):
        return 0


def test_runner_context_is_frozen_slotted_and_holds_its_fakes():
    from swarm.core.contexts import RunnerContext

    ctx = RunnerContext(
        routing=FakeRouting(),
        boxes=FakeBox(),
        history=FakeHistory(),
        telemetry=FakeTelemetry(),
        proof=FakeProof(),
        rebase=FakeRebase(),
        notify=FakeNotify(),
        exec=FakeExec(),
    )
    assert ctx.routing.lane("x") == {"id": "x"}
    assert isinstance(ctx.boxes, FakeBox)
    assert not hasattr(ctx, "__dict__")
    with pytest.raises(Exception):
        ctx.root = "/tmp"


def test_box_context_defaults_and_immutability():
    from swarm.core.contexts import BoxContext

    ctx = BoxContext(lane="fx", job_id="j1", tree_path="/tmp/tree", box=FakeBox(), exec=FakeExec())
    assert ctx.branch == "" and ctx.env == {} and ctx.extra_paths == ()
    with pytest.raises(Exception):
        ctx.lane = "other"


def test_landing_context_construction_and_defaults():
    from swarm.core.contexts import LandingContext

    ctx = LandingContext(
        root="/tmp/root",
        proof=FakeProof(),
        rebase=FakeRebase(),
        history=FakeHistory(),
        notify=FakeNotify(),
        exec=FakeExec(),
        routing=FakeRouting(),
    )
    assert ctx.telemetry is None
    assert ctx.proof.landed("/repo", "main") is True
    with pytest.raises(Exception):
        ctx.root = "/elsewhere"


def test_from_run_module_adapts_a_simple_namespace_stub():
    from swarm.core.contexts import RunnerContext, from_run_module

    routing, box, hist, tele, proof, rebase, notify = (
        FakeRouting(), FakeBox(), FakeHistory(), FakeTelemetry(), FakeProof(), FakeRebase(), FakeNotify(),
    )

    def run_cmd(cmd, *a, **k):
        return 0

    stub = types.SimpleNamespace(
        routing=routing, sandbox=box, sr=hist, telemetry=tele, lp=proof,
        rebase=rebase, done_push=notify, run_cmd=run_cmd, ROOT="/tmp/root", tool=object(),
    )
    ctx = from_run_module(stub)
    assert isinstance(ctx, RunnerContext)
    assert ctx.routing is routing
    assert ctx.boxes is box
    assert ctx.history is hist
    assert ctx.telemetry is tele
    assert ctx.proof is proof
    assert ctx.rebase is rebase
    assert ctx.notify is notify
    assert ctx.exec is run_cmd
    assert ctx.root == "/tmp/root"


def test_from_run_module_missing_required_helper_raises():
    from swarm.core.contexts import from_run_module

    with pytest.raises(AttributeError):
        from_run_module(types.SimpleNamespace())


def test_contexts_has_zero_forbidden_imports():
    tree = ast.parse(SRC.read_text())
    forbidden = {"swarm.boxes", "boxes", "runner", "app", "cli", "ops_loop", "swarm.core.runner"}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            found.add(mod)
            found.update(f"{mod}.{alias.name}" if mod else alias.name for alias in node.names)
    bad = {name for name in found if name in forbidden or name.split(".")[0] in {"boxes", "runner", "app", "cli", "ops_loop"}}
    assert bad == set(), bad
