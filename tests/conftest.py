"""Shared hermetic fixtures for the end-to-end safety tests.

Adapted from the old routing fixture (routing config), the old merge train tests (git repo/worktree helpers)
and test_reliability_1220.py (fresh module import against a temporary routing file). No live
state or real crss/bus/systemctl/notify calls.
"""
import atexit
import importlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
for p in (REPO / "src", REPO):
    if str(p) not in sys.path: sys.path.insert(0, str(p))
_py = [str(REPO / "src"), str(REPO)]
os.environ["PYTHONPATH"] = os.pathsep.join([*_py, *(p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p not in _py)])
if str(REPO / "tests") not in sys.path:
    sys.path.append(str(REPO / "tests"))
import tmpiso  # noqa: E402  (the shared tempdir-isolation helper: pytest's session fixture and plain-script test files both use it)
try:
    import testguard
    testguard.install()
except ModuleNotFoundError:
    pass

# No test sees the host's own home (config, ssh keys, caches) unless it sets one.
_home = pathlib.Path(tempfile.mkdtemp(prefix="swarm-test-home-"))
os.environ["HOME"] = str(_home)
atexit.register(shutil.rmtree, _home, True)

# Never the machine's own config, nor one the shell or a box set: a copy of the example, since a test may write it.
_cfg = pathlib.Path(tempfile.mkdtemp(prefix="swarm-test-routing-")) / "routing.json"
_r = json.loads((REPO / "examples/routing.example.json").read_text())
_r["site"] = {k: v for k, v in _r["site"].items() if v}   # an empty value in the example would hide a default a test sets
_r["site"].update(launcher="launcher-a", coordinator="coordinator-a", fallback="status-desk", session_prefix="mux_")   # the example leaves the seats empty
_cfg.write_text(json.dumps(_r))
os.environ["SWARM_ROUTING"] = str(_cfg)
atexit.register(shutil.rmtree, _cfg.parent, True)
import swarm.cli  # noqa: E402,F401  (it and swarm.app set the hooks between the modules, as every entry point does)
for _k, _v in (("NAME", "t"), ("EMAIL", "t@t")):   # a clean machine has no git identity
    os.environ.setdefault("GIT_AUTHOR_" + _k, _v); os.environ.setdefault("GIT_COMMITTER_" + _k, _v)

SCHEDULE = {"total": 8, "step_s": 60, "spacing_s": 0, "limit_s": 3600, "hard_limit_s": 5400,
            "subq_max_bytes": 200_000, "progress_window_s": 300, "poll_s": 5,
            "load_stop": 1e9, "load_resume": 1e9, "host_jobs": 99}

TUNING = {"max_attempts": 4, "rate_attempts": 4, "go_max_age_s": 5 * 3600, "meter_retry_s": 300,
          "mem_reserve_kb": 1_000_000, "heavy_bytes": 10_000_000, "hamster_max": 26000,
          "default_priority": 5, "provider_retry_s": 60, "after_grace_s": 120, "stream_quiet_s": 20,
          "stall_work_s": 300, "stall_review_s": 900, "stall_devin_s": 1800}


def lane(tool="opencode", model="test/model", gateway="test", cap=1, privacy="any", **kw):
    return {"tool": tool, "model": model, "gateway": gateway, "privacy": privacy,
            "cap": cap, "time_limit_s": 3600, "cost": "test", **kw}


def write_routing(path, lanes, schedule=None, kinds=None, fill=None, repos=None, tuning=None, **extra):
    path = pathlib.Path(path)
    r = {
        "lanes": lanes,
        "kinds": kinds or {"build": list(lanes)},
        "repos": {"workspace": str(pathlib.Path(path).parent / "workspace"), "public": [], "safe": [], "private": [], "shared_dirs": []},
        "quota": {"go_stop_percent": {}},
        "schedule": {**SCHEDULE, **(schedule or {})},
        "tuning": {**TUNING, **(tuning or {})},
        "tick": {"offload_load": 1e9, "offload_jobs": 99, "daily_usd": 10},
        "limits": {"job_mem_max": "4G"},
        "agent37": {"pool_max": 0},
        "site": {"launcher": "launcher-a", "coordinator": "coordinator-a", "fallback": "status-desk", "session_prefix": "mux_",
                 "first_repos": ["repo-a", "repo-b"], "first_jobs": ["desk-a", "desk-b"]},
    }
    if fill is not None:
        r["fill"] = fill
    if repos is not None:
        r["repos"].update(repos)
    r.update(extra)
    path.write_text(json.dumps(r))
    return path


@pytest.fixture
def configure(tmp_path, monkeypatch):
    """configure({"ops.units": ["a.service"]}): this test's config is the current one with these keys set."""
    def set_keys(keys):
        r = json.loads(pathlib.Path(os.environ["SWARM_ROUTING"]).read_text())
        for key, value in keys.items():
            *parents, last = key.split(".")
            at = r
            for p in parents: at = at.setdefault(p, {})
            at[last] = value
        p = tmp_path / "configured.json"
        p.write_text(json.dumps(r))
        monkeypatch.setenv("SWARM_ROUTING", str(p))
    return set_keys


def isolate(lanes, **kw):
    """Write a temporary routing.json, point SWARM_ROUTING at it, and return its directory."""
    fix = pathlib.Path(tempfile.mkdtemp())
    atexit.register(shutil.rmtree, fix, True)
    p = write_routing(fix / "routing.json", lanes, **kw)
    os.environ["SWARM_ROUTING"] = str(p)
    return fix


_BOX_FILES = set()


def note_box_files(text):
    """A test whose "box" is this host leaves the box's own /tmp files here, and no box reset removes them: do it at exit."""
    if not _BOX_FILES: atexit.register(_drop_box_files)
    _BOX_FILES.update(re.findall(r"/tmp/(bg\d{15,}|(?:job-)?[\w-]+-[0-9a-f]{16})\b", text))


def _drop_box_files():
    for n in _BOX_FILES:
        shutil.rmtree(f"/tmp/{n}", ignore_errors=True)
        for p in pathlib.Path("/tmp").glob(n + ".*"): p.unlink(missing_ok=True)


def git(cwd, *args, env=None, check=True, input=None):
    e = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if env:
        e.update(env)
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True,
                          text=True, input=input, env=e).stdout


_mkrepo_template = None
def _mkrepo_template_dir():
    global _mkrepo_template
    if _mkrepo_template is None:
        d = pathlib.Path(tempfile.mkdtemp(prefix="swarm-repo-template-"))
        atexit.register(shutil.rmtree, d, True)
        git(d, "init", "-q", "-b", "main")
        git(d, "config", "user.name", "t")
        git(d, "config", "user.email", "t@t")
        (d / "a.txt").write_text("base\n")
        git(d, "add", "-A")
        git(d, "commit", "-qm", "base")
        _mkrepo_template = d
    return _mkrepo_template


@pytest.fixture(scope="session")
def git_template():
    """The session's pre-initialized repository: clone_repo/mkrepo copy it instead of running git init per test."""
    return _mkrepo_template_dir()


def clone_repo(dest, template=None):
    """A fresh copy of the template repo: its own .git, branches and commits, initialized once per session."""
    path = pathlib.Path(dest)
    template = pathlib.Path(template) if template is not None else _mkrepo_template_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template, path, dirs_exist_ok=True)
    return path


def mkrepo(path, template=None):
    path = pathlib.Path(path)
    filled = path.is_dir() and any(path.iterdir())
    clone_repo(path, template)
    if filled:   # files that were there first belong to the base commit
        git(path, "add", "-A")
        git(path, "commit", "-q", "--amend", "-m", "base")
    return path


class FakeClock:
    """Deterministic wall clock: time.time/time_ns and time.sleep never wait; sleep advances the clock."""

    def __init__(self, start=1_700_000_000.0):
        self._now = float(start)

    def now(self):
        return self._now

    def advance(self, seconds):
        self._now += float(seconds)
        return self._now

    def sleep(self, seconds):
        self.advance(max(0.0, float(seconds)))

    def patch(self, monkeypatch, *modules):
        monkeypatch.setattr(time, "time", self.now)
        monkeypatch.setattr(time, "time_ns", lambda: int(self._now * 1_000_000_000))
        monkeypatch.setattr(time, "sleep", self.sleep)
        for mod in modules:
            attr = getattr(mod, "time", None)
            if callable(attr) and not isinstance(attr, types.ModuleType):
                monkeypatch.setattr(mod, "time", self.now)
            sleep = getattr(mod, "sleep", None)
            if callable(sleep) and not isinstance(sleep, types.ModuleType):
                monkeypatch.setattr(mod, "sleep", self.sleep)
        return self


@pytest.fixture
def fake_clock(monkeypatch):
    return FakeClock().patch(monkeypatch)


def commit(path, name, when, env=None):
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    if env:
        e.update(env)
    (pathlib.Path(path) / "a.txt").write_text(name)
    git(path, "add", "a.txt")
    git(path, "commit", "-qm", name, env=e)
    return git(path, "rev-parse", "HEAD").strip()


def commit_file(repo, rel, text, msg, when):
    p = pathlib.Path(repo) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    git(repo, "add", rel)
    e = {"GIT_AUTHOR_DATE": f"@{int(when)} +0000", "GIT_COMMITTER_DATE": f"@{int(when)} +0000"}
    git(repo, "commit", "-qm", msg, env=e)
    return git(repo, "rev-parse", "HEAD").strip()


def age_tree(root, when):
    for dp, ds, fs in os.walk(root):
        for x in ds + fs:
            try:
                os.utime(os.path.join(dp, x), (when, when), follow_symlinks=False)
            except OSError:
                pass
    os.utime(root, (when, when))


@pytest.fixture(autouse=True)
def _has_user_systemd(_operator_owner_restored, monkeypatch):
    """Job tests run the same on a machine without a systemd user session; the test of that message turns it off again.
    It asks for _operator_owner_restored so that monkeypatch undoes its patches first and the owner module is put back last."""
    from swarm.core import needs
    monkeypatch.setattr(needs, "systemd_user_ok", lambda: True)


@pytest.fixture(autouse=True)
def _own_snapshot_cache(tmp_path, monkeypatch):
    """Never write box snapshot bundles or slot locks into the live /var/tmp cache."""
    from swarm.boxes import job
    monkeypatch.setattr(job, "SNAP_CACHE", tmp_path / "cache")
    monkeypatch.setattr(job, "SNAP_LOCKS", tmp_path)


@pytest.fixture(autouse=True)
def _own_clean_tmp(tmp_path_factory, monkeypatch):
    """Never let a test's tidy() sweep the host's real /tmp or its tmp sweep read live host files: point clean.TMP (and the /tmp/opencode dir derived from it) at a per-test dir."""
    from swarm.core import clean
    monkeypatch.setattr(clean, "TMP", os.path.realpath(tmp_path_factory.mktemp("clean-tmp")))


@pytest.fixture(scope="session", autouse=True)
def _run_tmp():
    """Catch unpaired mkdtemp calls in standalone pytest runs and their children."""
    parent = tempfile.gettempdir()
    owned = pathlib.Path(parent).name.startswith(("swarm-j-", "swarm-check-"))   # the job removes its own folder
    d = tmpiso.isolate(prefix="swarm-t-", dir=parent if owned else "/tmp", remove=not owned)
    try:
        with pytest.MonkeyPatch.context() as patch:
            for key in ("TMPDIR", "TEMP", "TMP"):
                patch.setenv(key, d)
            patch.setattr(tempfile, "tempdir", d)  # Python caches gettempdir() before fixtures start.
            stub = pathlib.Path(d, "bin", "boxrun")   # a landing test in the swarm's own repo would take a real box slot, and wait 2 min for one when the box is full
            stub.parent.mkdir(); stub.write_text("#!/bin/sh\nexit 75\n"); stub.chmod(0o755)
            patch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")
            yield d
    finally:
        pass   # tmpiso.isolate registered the folder's removal at process exit (also when tests fail), once pytest, which still tidies in here, has exited


@pytest.fixture(scope="session", autouse=True)
def _own_box_tmp():
    """Box jobs run on this host in tests keep their /tmp files in one temp dir for the run, removed at exit, so a detached job still finishing keeps its files."""
    from swarm.boxes import job
    d = pathlib.Path(tempfile.mkdtemp(prefix="swarm-box-test-"))
    atexit.register(shutil.rmtree, d, True)
    old = job.TMP; job.TMP = str(d)
    try: yield
    finally: job.TMP = old


@pytest.fixture(autouse=True)
def _own_mirror(monkeypatch):
    """A shell's mirror or state settings override a test's own config: a sync in a test would reach the real mirror."""
    for key in [k for k in os.environ if k.startswith("SWARM_MIRROR_")] + ["SWARM_ROOT"]:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _roots_restored():
    """point_root sets SWARM_ROOT and module globals by hand; put them back so no test leaks a temp dir into the next."""
    from swarm.core import paths as _paths, telemetry_parse as _tp
    old, root, home = os.environ.get("SWARM_ROOT"), getattr(sys.modules.get("swarm.cli"), "ROOT", None), _paths.ROOT
    yield
    while _UNDO: setattr(*_UNDO.pop())
    if root and (cli := sys.modules.get("swarm.cli")): cli.ROOT = root   # the groom and fill point the command at their own ROOT
    _tp.ROOT = home   # a fresh telemetry module loaded mid-test points the shared owner at its temp ROOT
    if old is None: os.environ.pop("SWARM_ROOT", None)
    else: os.environ["SWARM_ROOT"] = old


_UNDO = []


def _set(mod, attr, val):
    _UNDO.append((mod, attr, getattr(mod, attr)))
    setattr(mod, attr, val)


def point_root(root, *mods):
    """Point every module's ROOT (and standard state attributes) at the temp dir; SWARM_ROOT too."""
    root = pathlib.Path(root)
    os.environ["SWARM_ROOT"] = str(root)
    for m in mods:
        if hasattr(m, "ROOT"):
            _set(m, "ROOT", root)
        for attr, sub in (("QUEUE", "queue"), ("TAKEN", "taken"), ("DONE", "done"),
                          ("OUT", "out"), ("WORK", "work"), ("LIVE", "live")):
            if hasattr(m, attr):
                _set(m, attr, root / sub)
        if hasattr(m, "sw") and hasattr(m.sw, "ROOT"):
            _set(m.sw, "ROOT", root)
    return root


def healthy_host(monkeypatch, *mods):
    """Pin host capacity probes to a healthy host: load/memory reads must not decide a test.

    host_busy() reads /proc/meminfo and the load average, host_mem_ok() reads mem_avail(); on a small
    or busy CI box both would hold every start and the lane would never run. This is environment setup,
    not the behaviour under test (the same assignment the older tests make directly)."""
    for m in mods:
        monkeypatch.setattr(m, "host_busy", lambda: False, raising=False)
        monkeypatch.setattr(m, "mem_avail", lambda: 64_000_000, raising=False)
        owner = getattr(m, "_offload", None)
        if owner is not None:
            monkeypatch.setattr(owner, "host_busy", lambda: False, raising=False)
            monkeypatch.setattr(owner, "mem_avail", lambda: 64_000_000, raising=False)


class Stack:
    def __init__(self, root, routing, cfg_dir, tmp):
        self.root = root
        self.routing = routing
        self.cfg_dir = cfg_dir
        self.tmp = tmp

    def write_routing(self, lanes, **kw):
        return write_routing(self.routing, lanes, **kw)

    def load(self, name):
        if name == "run":   # the wired queue runner; the CLI starts it, and sets the hooks notify reads
            importlib.import_module("swarm.cli")
            return importlib.import_module("swarm.app").runner()
        return importlib.import_module(name)


def _drop_runner_state():
    """Drop the package modules that hold runner state (pools, reviews, gates) and their attributes on the package, so a
    new runner reloads the test routing into them and re-points each module's configure() at itself."""
    sys.modules.pop("run", None)   # the wired runner answers to this name
    for mod in ("app", "cli", "commands", "commands.context", "commands.options", "ops_loop", "fill", "addons.feed", "addons.land_share", "addons.sync_public", "boxes.ssh",
                "core.pools", "core.reviews", "core.gates", "core.notify", "core.groom", "core.queue", "core.campaign", "addons.reports",
                "core.telemetry", "core.telemetry_boxes", "core.telemetry_host", "core.telemetry_export", "core.telemetry_ingest",
                "core.claim", "core.worktree", "core.execute", "core.worker", "core.runner", "boxes.offload", "boxes.group", "boxes.pins",
                "boxes.mirror", "boxes.shared", "boxes.providers"):
        parent, _, name = f"swarm.{mod}".rpartition(".")
        sys.modules.pop(f"swarm.{mod}", None)
        parent = sys.modules.get(parent)
        if parent is not None and name in vars(parent):
            delattr(parent, name)


@pytest.fixture
def swarm_stack(tmp_path, monkeypatch):
    """Factory: make(lanes, **routing_kw) -> Stack with fresh project modules when imported."""
    from swarm.core import paths
    made = []
    before = dict(sys.modules)

    def make(lanes, dirs=("queue", "taken", "done", "out", "work", "live"), **kw):
        n = len(made)
        root = tmp_path / f"root{n}"
        for d in dirs:
            (root / d).mkdir(parents=True)
        (root / "STATUS.tsv").write_text("")
        cfg_dir = tmp_path / f"cfg{n}"
        cfg_dir.mkdir(parents=True)
        routing = write_routing(cfg_dir / "routing.json", lanes, **kw)
        monkeypatch.setenv("SWARM_ROUTING", str(routing))
        monkeypatch.setenv("SWARM_ROOT", str(root))
        monkeypatch.setattr(paths, "ROOT", paths.state_root())
        from swarm.core.landing import proof as _proof
        monkeypatch.setattr(_proof, "ROOT", paths.ROOT)
        _drop_runner_state()
        st = Stack(root, routing, cfg_dir, tmp_path)
        monkeypatch.setattr(st.load("swarm.boxes.agent37"), "available", lambda: False)   # no key read, no lookup: every brief runs on the host
        monkeypatch.setattr(st.load("swarm.boxes.offload"), "mem_avail", lambda: 64_000_000)   # this machine's free memory must not decide a test
        monkeypatch.setattr(st.load("swarm.core.notify"), "completion_push", lambda *a, **k: None)   # its thread would outlive the test and read the live config
        made.append(st)
        return st

    yield make
    _drop_runner_state()
    sys.modules.update({n: m for n, m in before.items() if n not in sys.modules})   # other files keep the modules they imported
    if made: sys.modules["swarm.app"].wire()   # and the hooks point at those again


class FakeBin:
    """Temporary executables first on PATH; every invocation appends its argv to calls.log."""

    def __init__(self, directory, monkeypatch):
        self.dir = pathlib.Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.log = self.dir / "calls.log"
        self.log.write_text("")
        monkeypatch.setenv("PATH", f"{self.dir}:{os.environ.get('PATH', '')}")

    def add(self, name, body=""):
        p = self.dir / name
        p.write_text("#!/bin/sh\n"
                     f"printf '%s %s\\n' {shlex.quote(name)} \"$*\" >> {shlex.quote(str(self.log))}\n"
                     + body + "\n")
        p.chmod(0o755)
        return p

    def calls(self):
        return self.log.read_text()

    def add_runner_fakes(self, opencode_body=""):
        self.add("systemctl", "exit 0")
        self.add("systemd-run",
                 'while [ $# -gt 0 ]; do\n'
                 '  case "$1" in\n'
                 '    --user|--scope|-q|--quiet) shift;;\n'
                 '    --unit|-p) shift 2;;\n'
                 '    --) shift; break;;\n'
                 '    -*) shift;;\n'
                 '    *) break;;\n'
                 '  esac\n'
                 'done\n'
                 'while [ "$(basename "$1")" = nice ] || [ "$(basename "$1")" = ionice ]; do\n'
                 '  shift; while [ $# -gt 0 ] && [ "${1#-}" != "$1" ]; do [ "$1" = "-n" ] && shift 2 || shift; done\n'
                 'done\n'
                 'exec "$@"')
        self.add("ionice", 'while [ "${1#-}" != "$1" ]; do shift; done\nexec "$@"')
        self.add("opencode", opencode_body or 'echo ok')


@pytest.fixture
def fake_bin(tmp_path, monkeypatch):
    return FakeBin(tmp_path / "bin", monkeypatch)


@pytest.fixture(autouse=True)
def _operator_owner_restored():
    """Flat modules forward attribute patches to their owner; a test patching ops_loop.guard_duty must not leave the
    owner module pointing at ops_loop's wrapper, or the next fresh import of ops_loop NameErrors at its wiring line."""
    from swarm.addons import operator as _operator
    name = _operator.__name__
    saved = dict(vars(_operator))
    pkg = sys.modules.get("swarm.addons")
    had_attr = pkg is not None and getattr(pkg, "operator", None) is _operator
    try:
        yield
    finally:
        vars(_operator).clear(); vars(_operator).update(saved)
        sys.modules[name] = _operator
        if pkg is not None and had_attr:
            pkg.operator = _operator
