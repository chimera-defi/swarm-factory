"""The swarm command: `swarm status` is the hourly read; `swarm add` validates and queues a brief. Settings live in the routing config."""
import argparse, collections, contextlib, difflib, importlib, io, json, logging, os, pathlib, re, shlex, shutil, subprocess, sys, tempfile, time, types

from swarm.adapters import probe
from swarm.adapters.probe import offpeak_backlog, quota_pulse_lines  # noqa: F401  (queue.py reads offpeak_backlog through env.sw)
from swarm.addons import lazy
_bench, feed, _feedback, media = lazy("bench"), lazy("feed"), lazy("feedback"), lazy("media")
_operator, pulse, reports, _research = lazy("operator"), lazy("pulse"), lazy("reports"), lazy("research")
scorecard, tokens, _top, _ui = lazy("scorecard"), lazy("tokens"), lazy("top"), lazy("ui")
unlanded, views = lazy("unlanded"), lazy("views")
from swarm.app import FILL, OPS, routing, runner
from swarm.boxes import agent37, hamster, offload, mirror
from swarm.core import (allocator as _allocator, brief as _brief, campaign as _campaign, config as _config, derived as _derived, history as _history,
                        mirror as _mirror, notify as recipient, privacy, queue as _queue, release as _release, reviews as _reviews,
                        settings as _settings, state as _ops_state, telemetry as _telemetry, tools, quota as _quota)
from swarm.core.config import load
from swarm.core.history import counts as status_counts, report_outcome as outcome, restart_ages, resumed_attempts, running
from swarm.core.landing import archive as _archive, batch as _landing_batch, branch as _branch, proof as lp, ready as _ready, state as _landing_state, train as _train
from swarm.core.landing.state import ready_path, ready_rows
from swarm.core import needs
from swarm.core.paths import CODE, ROOT, only_installed, tool
from swarm.core.quota import go_meter, go_summary
from swarm.core.requeue import repo_candidates
from swarm.commands import ACTS, NEEDS, READS, READS_TELEMETRY, adopt as _adopt, bind as _bind_commands, context as _context, options as _options
from swarm.commands import admin as _cmd_admin, boxes as _cmd_boxes, landing as _cmd_landing, queue as _cmd_queue, status as _cmd_status

ROUTING = _config.PATH
brief_reason, sr = _brief, _history

def _ops():
    """The maintenance module, loaded on first use: it imports this one."""
    return importlib.import_module(OPS)

def _late(name): return lambda *a, **k: getattr(_ops(), name)(*a, **k)

_adopt(globals(), _cmd_queue, _cmd_landing, _cmd_status, _cmd_boxes, _cmd_admin)

_wired = _context.wire(globals())
CRSS, nudge = _wired.CRSS, _wired.nudge
_tested_owner_pr, _nudge_held, _nudge_send, _nudge_ctx = _wired.tested_owner_pr, _wired.nudge_held, _wired.nudge_send, _wired.nudge_ctx

KEYS = _options.KEYS
MAX_BRIEF = _options.MAX_BRIEF
TEMPLATE = _options.TEMPLATE
OPTIONAL = _options.OPTIONAL
_arg = _options.arg
FLAG, INT = _options.FLAG, _options.INT

def __getattr__(name):
    if name == "BRIEF_FIX": return views.BRIEF_FIX
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

def acts(a):
    """True when this command line changes something a copy of the code must leave alone: anything outside its own state
    directory, and everything but a read when that directory (SWARM_ROOT) belongs to an installed swarm."""
    if (ROOT / "current").exists() and a.cmd not in READS and not getattr(a, "dry_run", False) and not getattr(a, "dry", False): return True
    return {"caps": lambda: bool(a.pairs), "wait": lambda: a.on_done, "ops": lambda: not a.dry, "deploy": lambda: (CODE / ".git").is_file(),
            "landed-verify": lambda: a.apply, "doctor": lambda: bool(a.lanes), "drops": lambda: a.requeue and not a.dry_run,
            "init": lambda: False}.get(a.cmd, lambda: a.cmd in ACTS and not getattr(a, "dry_run", False))()

def _unmet(cmd):
    """What to configure before cmd can run, or ""."""
    if cmd not in NEEDS: return ""
    key, value = NEEDS[cmd]
    try: conf = load()
    except SystemExit: conf = {}
    if key == "sandbox":
        have = (conf.get("sandbox") or {}).get("provider") or []
        return "" if value in ([have] if isinstance(have, str) else have) else f'"{value}" in sandbox.provider'
    return "" if any(v.get(key) == value for v in (conf.get("lanes") or {}).values()) else f'a lane with "{key}": "{value}"'

def _command_names():
    return {n for row in COMMANDS for n in row[0].split()} | {"hamster", "help"}

def _own_command(word, args):
    """Run a command of site.passthrough in place of this process; a word nobody knows ends in one line."""
    passthrough = _settings.get("site.passthrough")
    if not isinstance(passthrough, dict): passthrough = {}
    if cmd := passthrough.get(word):
        raw = [cmd] if isinstance(cmd, str) else cmd
        if not isinstance(raw, (list, tuple)) or not raw or not all(isinstance(x, str) for x in raw):
            sys.exit(f"swarm {word}: site.passthrough must be a command string or a list of strings")
        cmd = [os.path.expanduser(x) for x in raw]
        try: os.execvp(cmd[0], [*cmd, *args])
        except OSError as e: sys.exit(f"swarm {word}: cannot run {cmd[0]} ({e.strerror}); see site.passthrough")
        except ValueError: sys.exit(f"swarm {word}: cannot run {cmd[0]!r}; see site.passthrough")
    if need := _unmet(word):
        only_installed(f"swarm {word}")
        sys.exit(f"swarm {word}: needs {need} in {_config.active_path()}")
    names = _command_names()
    if word and not word.startswith("-") and word not in names:
        matches = difflib.get_close_matches(word, names, n=1)
        hint = f" did you mean 'swarm {matches[0]}'?" if matches else ""
        sys.exit(f"swarm: no command {word!r};{hint} swarm --help lists them, site.passthrough in {_config.active_path()} adds your own")

def main():
    started, failed = time.monotonic(), False
    try:
        try:
            _own_command(*(sys.argv[1:2] or [""]), sys.argv[2:])
            if sys.argv[1:2] == ["hamster"]:   # its own flags come before the brief, which argparse cannot pass through
                sys.exit(hamster.main(sys.argv[2:]))
            try:
                try:
                    _main()
                finally:
                    sys.stdout.flush()
            except BrokenPipeError:
                devnull = os.open(os.devnull, os.O_WRONLY)
                os.dup2(devnull, sys.stdout.fileno())
                raise SystemExit(0)
        except SystemExit as e:
            failed = e.code not in (0, None); raise
        except BaseException:
            failed = True; raise
    finally:
        verb = (sys.argv[1:2] or [""])[0]   # a mistyped word may be a path or a name: keep known commands only
        help_only = any(w in ("-h", "--help") for w in sys.argv[1:]) or sys.argv[1:2] == ["help"]
        if not help_only:
            _telemetry.record_usage("command", verb if verb in _command_names() else "other", time.monotonic() - started, failed)

COMMANDS = _bind_commands(globals())

def _main():
    p = argparse.ArgumentParser(prog="swarm", description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    for row in COMMANDS:
        names, help, fn, args, *opts = row
        if _unmet(names): continue
        f = globals().get(fn.__name__, fn)
        extra = dict(opts[0]) if opts else {}
        sub = extra.pop("sub", None)
        for n in names.split():
            c = s.add_parser(n, help=help, **extra); c.set_defaults(f=f)
            for spec in args: _arg(c, spec)
            if sub:
                ns = c.add_subparsers(dest="action", required=True)
                for sn, sargs in sub:
                    sp = ns.add_parser(sn); sp.set_defaults(f=f)
                    for spec in sargs: _arg(sp, spec)
    argv = sys.argv[1:]
    if argv[:1] == ["help"]: argv = argv[1:] + ["--help"] if len(argv) > 1 else ["--help"]
    a = p.parse_args(argv or None)
    if sys.argv[1:2] == ["help"]: p.error("expected help [COMMAND [SUBCOMMAND]]")
    if acts(a): only_installed(f"swarm {a.cmd}")
    need_ready = a.cmd in READS_TELEMETRY
    if need_ready and a.cmd in ("pulse", "now") and not (getattr(a, "fresh", False) or getattr(a, "lane", None) or getattr(a, "json", False) or getattr(a, "hours", 24) not in (None, 24)):
        try: (ROOT / "PULSE_SNAPSHOT.md").read_text(); need_ready = False
        except (OSError, UnicodeDecodeError): pass
    if need_ready: _telemetry.ready()
    a.f(a)

if __name__ == "__main__":
    main()
