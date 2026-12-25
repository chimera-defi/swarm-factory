"""boxes/hamster: the Hamster service behind the BoxProvider protocol, and the
moved client still honours a patch on the flat module's ``call``. No network: a
fake ``call`` stands in for the service.
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest

from swarm.boxes import hamster
from swarm.boxes.base import BoxSpec
from swarm.boxes.hamster import HamsterBoxProvider


def provider(replies):
    calls = []

    def call(tool, args, *a):
        calls.append((tool, args))
        return replies[tool]

    return HamsterBoxProvider(call), calls


def test_offers_the_seven_box_calls():
    p = HamsterBoxProvider(lambda *a, **k: {})
    assert callable(p.create) and callable(p.list) and callable(p.cost)


def test_create_uses_the_repository_call_and_returns_a_box_info():
    p, calls = provider({"create": {"repository": "owner/swarm-x"}})
    info = p.create(BoxSpec(size="small", image="img", project="proj"))
    assert info.provider == "hamster" and info.project == "proj" and info.box_id.startswith("swarm-")
    assert calls[0][0] == "create" and calls[0][1]["path"].startswith("source/our-git/repositories")


def test_list_reads_the_source_repositories():
    p, calls = provider({"read": {"repositories": [{"fullName": "owner/a"}, {"fullName": "owner/b"}]}})
    assert [b.box_id for b in p.list()] == ["owner/a", "owner/b"]
    assert calls == [("read", {"path": "source"})]


def test_cost_reads_the_billing_balance():
    p, calls = provider({"get_billing": {"available": "1.25"}})
    assert p.cost("swarm-x") == 1.25
    assert calls[0][0] == "get_billing" and calls[0][1]["organizationId"] == p.org


@pytest.mark.parametrize("method,args,match", [
    ("upload", ("b", "local", "remote"), "upload"),
    ("exec", ("b", ["echo", "hi"]), "no command"),
    ("fetch", ("b", "remote", "local"), "fetch"),
    ("delete", ("b",), "delete"),
])
def test_calls_the_service_lacks_raise_a_clear_error(method, args, match):
    p = HamsterBoxProvider(lambda *a, **k: {})
    with pytest.raises(NotImplementedError, match=match):
        getattr(p, method)(*args)


def test_a_patch_on_the_flat_module_reaches_the_moved_client(monkeypatch):
    from swarm.boxes import hamster as flat
    seen = []

    def call(tool, args, *a):
        seen.append(tool)
        return {"status": "working", "invocationId": "i1"}

    monkeypatch.setattr(flat, "call", call)
    monkeypatch.setattr(flat.time, "sleep", lambda _s: None)
    assert flat.ask(flat.call, "b", limit=0)[0] == 124
    assert seen == ["create", "update"]


def test_an_answer_that_edits_outside_the_named_files_or_breaks_syntax_changes_nothing(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    for name in ("a.py", "other.py"):
        (repo / name).write_text("x = 1\n")
    block = "@@FILE {}\n@@FIND\nx = 1\n@@WITH\n{}\n@@END\n"
    good = block.format("a.py", "x = 2")
    for bad in (block.format("other.py", "x = 2"), block.format("a.py", "x = (")):
        assert hamster.apply(good + bad + "DONE\n", str(repo), ["a.py"], "s")[0] == 1
        assert (repo / "a.py").read_text() == "x = 1\n" and (repo / "other.py").read_text() == "x = 1\n"
