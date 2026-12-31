"""Add-ons: optional duties and read-only reports layered over core, loaded only when first used."""
import importlib, sys, threading

_lock = threading.RLock()
_proxies = {}
_after = {}


class _Lazy:
    def __init__(self, name):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)
        object.__setattr__(self, "_set", {})

    def _load(self):
        mod = self._mod
        if mod is None:
            with _lock:
                mod = self._mod
                if mod is None:
                    mod = self._mod = _loaded(importlib.import_module(self._name))
        return mod

    def __getattr__(self, name):
        if name in self._set: return self._set[name]
        return getattr(self._load(), name)

    def __setattr__(self, name, value):
        if name in ("_name", "_mod", "_set"): object.__setattr__(self, name, value)
        else: self._set[name] = value

    def __delattr__(self, name):
        if name in self._set: del self._set[name]
        else: object.__delattr__(self, name)

    def __repr__(self): return f"<lazy addon {self._name}>"


def _full(name):
    return name if name.startswith("swarm.") else f"swarm.addons.{name}"


def lazy(name):
    """A module proxy that imports the add-on (swarm.addons.name) on the first attribute access or call."""
    name = _full(name)
    with _lock:
        if name not in _proxies: _proxies[name] = _Lazy(name)
        return _proxies[name]


def _loaded(mod):
    """Run the after() hooks registered for mod, once it has finished importing."""
    with _lock:
        hooks = _after.pop(mod.__name__, ())
    for fn in hooks: fn(mod)
    return mod


def after(name, fn):
    """Run fn(module) once the add-on is loaded, or now when it already is."""
    name = _full(name)
    mod = sys.modules.get(name)
    if mod is not None: return fn(mod)
    with _lock:
        if (mod := sys.modules.get(name)) is not None: return fn(mod)
        _after.setdefault(name, []).append(fn)
