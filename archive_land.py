#!/usr/bin/env python3
"""Backward-compatible shim: branch archival now lives in swarm.core.landing.archive.

Flat callers and tests keep importing archive_land; attribute reads and writes (pytest's monkeypatch
included) forward to the moved module. The flat helpers the landing code must not import itself are
injected here as hooks, resolved lazily so monkeypatching the flat module still shows through.
"""
import importlib
import swarm_paths  # noqa: F401  (puts src/swarm on sys.path)
from swarm.core import flat as _flat
from swarm.core.landing import archive as _ar


def _hook(module, name):
    def call(*a, **k):
        return getattr(importlib.import_module(module), name)(*a, **k)
    return call


_HOOKS = {
    "_ROUTING_LOAD": ("routing", "load"), "_REPORT_ONLY": ("routing", "report_only"),
    "_VERDICT": ("land_ready", "verdict"), "_PARSE_VERDICT": ("land_ready", "parse_verdict"),
    "_DROPPED_BRANCHES": ("land_ready", "dropped_branches"),
    "_VALIDATE_WHY": ("swarm.core.history", "validate_why"), "_APPEND_DROPPED": ("swarm.core.history", "append_dropped"),
    "_APPEND_LANDED": ("merge_train", "_append_landed"),
    "_TIDY_CHANGES": ("ops_loop", "tidy_changes"), "_TIDY_REAP": ("ops_loop", "tidy_reap"),
    "_TIDY_GATHER": ("ops_loop", "gather"), "_TIDY_READ": ("ops_loop", "read"), "_TIDY_BUSY": ("ops_loop", "tidy_busy"),
    "_STATUS_FILE": ("swarm.core.history", "status_file"),
}
_CONSTS = {"_VERDICT_RX": ("land_ready", "RX"), "_CHAIN": ("land_share", "CHAIN"), "_REPORT_FILE": ("merge_train", "REPORT_FILE")}
for _attr, (_mod, _name) in _HOOKS.items(): setattr(_ar, _attr, _hook(_mod, _name))
for _attr, (_mod, _name) in _CONSTS.items(): setattr(_ar, _attr, getattr(importlib.import_module(_mod), _name))
_flat.forward(globals(), _ar)
