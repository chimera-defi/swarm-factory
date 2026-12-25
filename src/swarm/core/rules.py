"""Shared mapping/object lookup helpers for core.allocator (stdlib only)."""
from collections.abc import Mapping


def _val(o, key, default=None):
    v = o.get(key, default) if isinstance(o, Mapping) else getattr(o, key, default)
    return default if v is None else v


def _u(v):
    if v is None: return False
    return v.strip().lower() not in ("", "0", "false", "no", "none", "off") if isinstance(v, str) else bool(v)
