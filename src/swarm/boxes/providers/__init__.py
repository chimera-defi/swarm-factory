"""Box providers: each *.py file beside this one, or in the folder sandbox.provider_dir names, can run a job on another machine.
The file's name is the provider's name; sandbox.provider lists the names to try, in order. A file defines:

    available() -> bool                 configured and reachable now
    open(job)                           a context manager that yields a box id and removes the box when it ends, also on an error
    drs(did, cmd, timeout, env=None)    run a shell command there: (exit code, the text the command printed between <<< and >>>)
    put(did, path, data) -> bool        write bytes, or a local file given as a pathlib.Path, to a path on the box
    get(did, path) -> bytes             read a file back

job has lane, task (id, brief, opts), tree, fresh (a second try: do not reuse a box), env, login and attach.
Optional, with these defaults:"""
import importlib.util, pathlib

from swarm.core import settings

HERE = pathlib.Path(__file__).resolve().parent
OPTIONAL = {
    "configured": None,        # configured at all (even unreachable); default: True
    "open_ok": None,           # may take a new job now; default: available()
    "why": None,               # reason text when not ready; default: ""
    "ready": None,             # ready(job) -> bool: may take this job; default: available()
    "slot_free": lambda: True, # room for one more job
    "take": lambda: True,      # take a slot without waiting; False: the next provider is tried
    "give": lambda: None,      # give that slot back
    "delete": None,            # delete(did): stop and remove a box at once (cancel)
    "backend": None,           # the object with drs, put and get; default: the file itself
    "OFFLOAD": True,           # takes jobs moved off this host; False: only briefs that say where: sandbox
    "PRIVATE": False,          # may hold private code
    "ENV": True,               # drs takes env
    "SURVIVES_RESTART": False, # a restarted runner finds its jobs again (needs a box record: agent37 and ssh)
    "resume_take": None,       # take the slot of an existing box when adopting it (ssh)
    "resume_give": None,       # give that slot back
    "FLAT": False,             # no per-job cost: tried before billed providers
    "KEY_ENV": False,          # open() carries box_key in env instead of putting its key file (agent37)
    "BUILTIN": False,          # configured even when sandbox.provider does not name it (ssh and agent37)
    "slots": None,             # slots() -> int: concurrent job capacity, when the provider reports one
    "metadata": None,          # metadata() -> dict: plain provider description for status output
}
_loaded = {}   # file -> (mtime, provider)


class Provider:
    def __init__(self, name, module):
        for k in ("available", "open"): setattr(self, k, getattr(module, k))
        for k, default in OPTIONAL.items(): setattr(self, k, getattr(module, k, default))
        self.name, self.backend = name, self.backend or module
        self.configured = self.configured or (lambda: True)
        self.open_ok = self.open_ok or self.available
        self.why = self.why or (lambda: "")
        self.ready = self.ready or (lambda job: self.available())
        for k in ("drs", "put", "get"): getattr(self.backend, k)   # a missing one is reported when the file is loaded, not in a job


def load(directory=None):
    """({name: Provider}, {name: why it did not load}) of the shipped files and those in directory (default sandbox.provider_dir), which win."""
    directory = directory or settings.path("sandbox.provider_dir"); found, broken = {}, {}
    for d in filter(None, (HERE, directory)):
        for p in sorted(pathlib.Path(d).glob("*.py")):
            if p.name == "__init__.py": continue
            try:
                at = p.stat().st_mtime_ns
                if _loaded.get(p, (None,))[0] != at:
                    spec = importlib.util.spec_from_file_location(f"_swarm_box_{p.stem}", p); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
                    _loaded[p] = at, Provider(p.stem, mod)
                found[p.stem] = _loaded[p][1]
            except Exception as e: broken[p.stem] = f"{type(e).__name__}: {e}"[:200]
    return found, broken
