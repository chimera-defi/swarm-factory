"""tests/testguard.py keeps a test off the live host; importing it again must not cost anything."""
import importlib
import sys


def test_a_second_import_adds_no_second_audit_hook(monkeypatch):
    added = []
    monkeypatch.setattr(sys, "addaudithook", added.append)
    monkeypatch.delitem(sys.modules, "testguard", raising=False)
    importlib.import_module("testguard").install()
    assert not added
