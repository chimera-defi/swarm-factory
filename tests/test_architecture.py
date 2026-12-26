"""docs/ARCHITECTURE.md is the source: its tables name every module, what it may import and its budget."""
import ast
import pathlib
import re
import subprocess

TOP = pathlib.Path(__file__).resolve().parents[1]
DOC = (TOP / "docs" / "ARCHITECTURE.md").read_text()
PKG = TOP / "src" / "swarm"
MOST = {"cycle": 4, "STATUS.tsv": 1, "landed.txt": 0, "routing.json": 3, "telemetry.db": 4}   # only ever lowered; tightened 24 Dec (cycle 15->4, STATUS.tsv 4->1, routing.json 10->3, telemetry.db 5->4 with routing_fixture, brief_reason, campaign, done_push, nudge gone)
STATE_OWNER = {"STATUS.tsv": "core/history", "landed.txt": "core/landing", "LAND_READY.tsv": "core/landing", "train.json": "core/landing",
               "rebase.json": "core/landing", "routing.json": "core/config", "telemetry.db": "core/telemetry",
               "queue/": "core/queue", "releases/": "core/release"}


def target():
    """{module: (allowed modules, budget)} from the target package table."""
    out = {}
    for line in DOC.splitlines():
        c = [x.strip() for x in line.strip("|").split("|")]
        if len(c) == 5 and re.fullmatch(r"(core|adapters|lanes|boxes|addons|hooks|swarm)/[\w/]+\.py|(cli|app)\.py", c[0]):
            out[c[0][:-3]] = (None if c[3] == "any" else {x.strip() for x in c[3].split(",")} - {"-"}, int(c[4]))
    return out


def flat():
    """The modules that still sit at the top of the repository: python, the shell scripts and the lander CLI."""
    try:
        names = subprocess.check_output(["git", "-C", str(TOP), "ls-files", "*.py", "swarm", "*.sh", "swarm-land"],
                                        text=True, stderr=subprocess.DEVNULL).split()
    except (OSError, subprocess.CalledProcessError):
        names = [p.name for p in TOP.iterdir() if p.is_file() and (p.suffix in (".py", ".sh") or p.name in ("swarm", "swarm-land"))]
    return {n.removesuffix(".py").removesuffix(".sh"): TOP / n for n in names if "/" not in n and not n.startswith("test_")}


def _package(path):
    """The package a file lives in, as dotted parts: src/swarm/core/secrets.py -> swarm.core; a top-level old module has none."""
    try:
        rel = path.relative_to(PKG)
    except ValueError:
        return []
    parts = ["swarm", *rel.parent.parts] if rel.parent.parts else ["swarm"]
    return parts


def imported(path):
    """Every module name path imports, at any depth: absolute, relative and dynamic (importlib.import_module, __import__)."""
    try:
        tree = ast.parse(path.read_text())
    except SyntaxError:
        return   # a shell script in flat() has no python imports
    pkg = _package(path)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            if n.level:
                if not pkg:
                    continue
                base_pkg = pkg[: len(pkg) - (n.level - 1)] if n.level > 1 else pkg
                if not base_pkg:
                    continue
                base = ".".join(base_pkg) + ("." + n.module if n.module else "")
                yield base
                for a in n.names:
                    yield f"{base}.{a.name}"
            elif n.module:
                yield from [n.module, *(f"{n.module}.{a.name}" for a in n.names)]
        elif isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if name in ("import_module", "__import__") and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                yield n.args[0].value


def largest_cycle(graph):
    reach = {}
    for m in graph:
        seen, todo = set(), [m]
        while todo:
            new = graph[todo.pop()] - seen
            seen |= new; todo += new
        reach[m] = seen
    return max((sum(1 for w in reach[m] if m in reach[w]) for m in graph), default=0)


def test_target_table_has_one_direction():
    t = target()
    assert len(t) > 25
    for m, (allowed, _) in t.items():
        if allowed is None: continue
        assert allowed <= set(t), f"{m} may import something without a row: {allowed - set(t)}"
        if m.startswith("core/"): assert not [a for a in allowed if a.startswith("addons/") or a.startswith("adapters/") and a != "adapters/base"], m
        if m.startswith("adapters/"): assert allowed <= {"adapters/base", "core/config", "core/secrets", "core/paths"}, m
    assert largest_cycle({m: set(t) - {m} if a is None else a for m, (a, _) in t.items()}) == 0


def module_of(f):
    """The table key of a package file: core/secrets.py -> core/secrets, core/__init__.py -> core/__init__, the root init -> swarm/__init__."""
    m = f.relative_to(PKG).as_posix()[:-3]
    return "swarm/__init__" if m == "__init__" else m


def test_package_follows_the_table():
    t = target()
    for f in PKG.rglob("*.py"):
        m = module_of(f)
        assert m in t, f"{m} has no row in docs/ARCHITECTURE.md"
        allowed, budget = t[m]
        assert len(f.read_text().splitlines()) <= budget, f"{m} is over its budget of {budget}"
        used = {n.removeprefix("swarm.").replace(".", "/") for n in imported(f) if n.startswith("swarm.")} & set(t)
        assert allowed is None or used <= allowed, f"{m} may not import {used - allowed}"
        assert not {n.split(".")[0] for n in imported(f)} & set(flat()) - {"swarm"}, f"{m} imports old code"


def test_old_modules_only_untangle():
    mods = {m: p for m, p in flat().items() if p.suffix == ".py" or p.name == "swarm-land" or p.name == "swarm"}
    graph = {m: {n.split(".")[0] for n in imported(p) if not n.startswith("swarm.")} & set(mods) - {m} for m, p in mods.items()}
    now = {"cycle": largest_cycle(graph)}
    now |= {s: sum(s in p.read_text() for p in mods.values()) for s in MOST if s != "cycle"}
    assert not {k: (v, MOST[k]) for k, v in now.items() if v > MOST[k]}, "more tangled than before"


def _owner_ok(mod, owner):
    return mod == owner or mod.startswith(owner + "/") or mod.startswith(owner + ".")


def test_single_state_owner():
    """Rule 3 inside the package: only the owner names its state. Old modules keep the transition counts of test_old_modules_only_untangle."""
    for f in PKG.rglob("*.py"):
        m = module_of(f)
        text = f.read_text().replace("telemetry.db_path(", "")   # asking the owner for the path is the allowed way
        for token, owner in STATE_OWNER.items():
            if token in text:
                assert _owner_ok(m, owner), f"{m} names {token}; only {owner} may"
    old = flat()
    now = {name: p.read_text() for name, p in old.items()}
    for token, owner in STATE_OWNER.items():
        if token not in MOST:
            continue
        for name, p in old.items():
            if _owner_ok(name, owner) or token not in now[name]:
                continue
            try:
                head = subprocess.run(["git", "-C", str(TOP), "show", f"HEAD:{p.relative_to(TOP).as_posix()}"],
                                      capture_output=True, text=True, check=True).stdout
            except (OSError, subprocess.CalledProcessError):
                head = now[name]
            assert token in head, f"old module {name} newly names {token} outside its owner"


def test_flat_falls_back_to_walking_without_git(monkeypatch):
    def no_git(*a, **k):
        raise subprocess.CalledProcessError(128, "git")
    monkeypatch.setattr(subprocess, "check_output", no_git)
    names = flat()
    assert {"ops_loop", "swarm", "swarm-land", "export"} <= set(names)
    assert not any(n.startswith("test_") for n in names)
