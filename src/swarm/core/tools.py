"""The tool a lane names (`tool: NAME`): what core knows about a command-line program that does a job.

One file per tool, NAME.py with a subclass of Tool in it, lies in swarm/adapters or in the user's own folder (site.adapters_dir).
app.py says where the folders are, so core never imports an adapter and never compares a tool's name. Guide: docs/ADAPTERS.md."""
import importlib.util, pathlib, re, sys


class Done(Exception):
    """Raised by Tool.command() when the job ends without a run: (state, detail), for example ("ok", "no-change")."""
    def __init__(self, state, detail="-"):
        super().__init__(state, detail); self.state, self.detail = state, detail


class Job:
    """One job as a tool sees it. Data: lane (its config object), id, cwd, prompt, brief (the text as queued), opts, review, build, limit (seconds),
    env (add variables here), model, variant, on_box, plus what core/worker.py passes for a tool without a checkout (see docs/ADAPTERS.md)."""
    def __init__(self, tool, lane, prompt, **facts):
        self.lane, self.prompt = lane, prompt
        self.id = self.cwd = self.brief = ""; self.opts, self.env = {}, {}; self.limit = 0
        self.model, self.variant, self.review, self.build, self.on_box, self.batch, self.json_log = lane.get("model"), None, False, False, False, None, False
        vars(self).update(facts)
        self.bin = tool.name if self.on_box else lane.get("bin") or tool.name   # `bin` is a program of this machine


class Tool:
    """The interface. A subclass sets what differs and writes command()."""
    name = ""                      # filled in from the file name
    program = ""                 # the program of this machine its jobs run; None: the tool's name, "": none
    install = ""                   # public shell command that installs that program; empty: none known
    loss = ""                      # what is off without it; empty: "NAME lanes cannot run"
    problem = ""                   # why no adapter could be loaded, else empty
    # what it is
    checkout = True                # works in a git checkout; False: one prompt to a remote API (no nice, memory cap, stall watch or load hold)
    any_model = False              # runs any model of any provider: core/pools.py picks model, key and fallback, and writes its provider config
    needs_model = True             # the lane must name a model
    privacy = ("any", "safe", "public")   # values of a lane's `privacy` it may be used with
    sign_in = False                # its program needs a signed-in account on the machine it runs on
    box_login = False              # that sign-in may be done on the user's own SSH box, so it can run there (False: the CLI stays on this host)
    # which jobs it takes
    builds = True                  # False: reviews only
    any_review = False             # may take a review that is pinned to another lane
    needs_repo = False             # refuses a job whose cwd is not a git repository
    box_overflow = False           # leaves a job for a lane that can use a box, and takes it when none did
    delivers = False               # with `sandbox: true` on the lane it builds in its own remote sandbox and pushes a branch: no load here
    diff_max = ""                  # no checkout: most bytes of diff it is sent, or the name of a limit of the runner
    box_program = box_runtime = "" # a script copied to a box before the job: where it goes there, and the file here
    # how it ends
    silent = False                 # prints nothing until it is done: silence is no stall
    rate_wait = False              # a rate limit in its output is waited out and the command run again
    retry_errors = False           # a provider error is worth another try on the same lane
    plan_stop = False              # its plan can run out: core asks before each start
    # what its log tells
    session_files = False          # its usage is in Claude Code's session files, not in the log
    log_usage = False              # usage() reads tokens, calls or cost from the log
    log_exposes = ""               # for the note when the log has no token counts
    effort_in_model = False        # its model ids end in the thinking effort (-high)
    # `swarm ask`
    asks = False                   # ask() is safe for a question from the user: it changes nothing

    def command(self, job):
        """The command line as a list. May add to job.env and set job.model. Raise Done(state, detail) to end the job without a run."""
        raise Done("fail tool", self.problem or f"the adapter {self.name} has no command()")

    def ask(self, job):
        """The command for one question in the empty folder job.cwd: `swarm doctor` sends every lane one, `swarm ask` only where asks is set."""
        return self.command(job)

    def connected(self, cwd):
        """For delivers = True: True when its sandbox can reach the repository at cwd, so that lane:any work may go there."""
        return False

    def edit_files(self, brief, cwd):
        """For checkout = False: the tracked files a brief names when command() can make that small edit itself (job.opts["edit"]), else []."""
        return []

    def usage(self, text):
        """Usage columns the log states (tokens_in, tokens_out, tok_cache_read, tool_calls, tps, cost_usd, ...); leave out what it does not. `note`: extra remark."""
        return {}

    def totals(self, text):
        """(usd, input tokens, output tokens, seconds) from a closing line that states all four, else None."""
        return None

    def failure(self, rc, text):
        """A short fixed label for why the run failed, else None."""
        return None

    def warning(self, text):
        """A short label for a run that ended well with something refused on the way, else an empty string."""
        return ""

    def plan_out(self, line):
        """True when an error line says that the plan is used up."""
        return False

    def quota_marker(self, lane, model):
        """The state file that records when this lane's plan was last used up; empty: none."""
        return ""

    def own_boxes(self, lane):
        """Name of the box provider that comes with the lane's account, else an empty string."""
        return ""

    def quota(self, lane):
        """Percent of the plan's window used, for a tool that can tell; None: not known here."""
        return None


_FOLDERS, _FOUND = [], {}


def configure(*folders):
    """Where adapters are looked up, first folder first; app.py calls this."""
    _FOLDERS[:] = [pathlib.Path(f).expanduser() for f in folders if f]; _FOUND.clear()


def _load(name):
    for folder in _FOLDERS:
        path = folder / f"{name}.py"
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or not path.is_file(): continue
        key = f"swarm_adapter_{name}"; spec = importlib.util.spec_from_file_location(key, path); mod = importlib.util.module_from_spec(spec)
        sys.modules[key] = mod
        try: spec.loader.exec_module(mod)
        except Exception as e: return _missing(name, f"adapter {path} does not load: {type(e).__name__}: {e}"[:300])
        cls = next((c for c in vars(mod).values() if isinstance(c, type) and issubclass(c, Tool) and c.__module__ == key), None)
        if cls: tool = cls(); tool.name = name; return tool
    return None


def _missing(name, why):
    tool = Tool(); tool.name, tool.problem = name, why
    return tool


def of(lane):
    """The adapter of a lane's config object or of a tool name. An unknown name gives a plain Tool whose `problem` says so."""
    name = str((lane.get("tool") if isinstance(lane, dict) else lane) or "")
    if name not in _FOUND: _FOUND[name] = _load(name) or _missing(name, f"no adapter for tool {name!r}: have {', '.join(names())}")
    return _FOUND[name]


def names():
    """Every tool found, by listing the folders."""
    stems = sorted({p.stem for f in _FOLDERS if f.is_dir() for p in f.glob("[a-z]*.py")})
    return [n for n in stems if not of_file(n).problem]


def of_file(name):
    if name not in _FOUND: _FOUND[name] = _load(name) or _missing(name, f"{name}.py holds no Tool")
    return _FOUND[name]


def ready():
    """True once app.py has named the folders (a script that reads only the config has none)."""
    return bool(_FOLDERS)


def problem(lane):
    """What is wrong with a lane's tool settings, else an empty string."""
    if not ready(): return ""
    tool = of(lane)
    if tool.problem: return tool.problem
    if lane.get("privacy") and lane["privacy"] not in tool.privacy: return f"tool {tool.name} may only be used with privacy {' or '.join(tool.privacy)}"
    return "needs a model" if tool.needs_model and not lane.get("model") else ""
