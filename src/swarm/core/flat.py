"""One module that answers for names living in several others (ops_loop and the runner).

Callers and tests read and patch attributes on the flat module. forward() sends every read, write and
delete of a moved name to the module that now owns it, so a patch reaches the running code.
"""
import inspect
import sys
import types


class _Env:
    """Live view of a flat module's globals plus optional hook methods, for owner functions taking env."""
    def __init__(self, mod, flat, hooks):
        self._mod, self._flat, self._hooks = mod, flat, hooks
    def __getattr__(self, name):
        if self._hooks is not None and hasattr(self._hooks, name): return getattr(self._hooks, name)
        return getattr(self._mod, name) if self._mod is not None else self._flat[name]


def _same_fn(value, orig):
    if value is orig: return True
    try:
        return (value.__module__ == orig.__module__ and value.__name__ == orig.__name__
                and value.__code__.co_code == orig.__code__.co_code
                and value.__code__.co_names == orig.__code__.co_names)
    except AttributeError:
        return False


def forward(flat, *owners, ctx=None):
    """flat: the flat module's globals(); owners: the modules its code moved to (the last wins on a shared name).
    ctx: hooks for an env handed to owner functions that take an `env` keyword."""
    module = sys.modules.get(flat["__name__"])
    registered = module is not None and vars(module) is flat   # an unregistered copy stays a plain module
    env = _Env(module if registered else None, flat, ctx) if ctx is not None else None
    owner, bound = {}, {}
    for mod in owners:
        for name, value in vars(mod).items():
            if name.startswith("__") or name == "annotations" or isinstance(value, types.ModuleType): continue
            if callable(value) and getattr(value, "__module__", None) not in (mod.__name__, None): continue
            owner[name] = mod
            if env is not None and callable(value) and "env" in inspect.signature(value).parameters:
                bound[name] = value
                def duty(*a, _name=name, _orig=value, _env=env, **k): return _orig(*a, env=_env, **k)
                duty.__name__, duty._orig = name, value
                flat.setdefault(name, duty)
            else:
                flat.setdefault(name, value)   # for tools that read __dict__ (pytest monkeypatch)

    class Flat(types.ModuleType):
        def __getattribute__(self, name):
            if name in owner:
                value = getattr(owner[name], name)
                return flat[name] if name in bound and _same_fn(value, bound[name]) else value
            return super().__getattribute__(name)

        def __getattr__(self, name):   # a name added to an owner after the import
            for mod in owners:
                if name in vars(mod): return getattr(mod, name)
            lazy = flat.get("__getattr__")
            if lazy is not None: return lazy(name)
            raise AttributeError(f"module {flat['__name__']!r} has no attribute {name!r}")

        def __setattr__(self, name, value):
            for mod in owners:   # every owner that has it: a patched clock or ROOT must reach them all
                if name in vars(mod): setattr(mod, name, getattr(value, "_orig", value))
            super().__setattr__(name, value)

        def __delattr__(self, name):
            if name not in owner: return super().__delattr__(name)
            for mod in (super(), owner[name]):
                try: mod.__delattr__(name)
                except AttributeError: pass

    if registered:
        module.__class__ = Flat
