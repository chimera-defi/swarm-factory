# Add a tool

A lane names the program that does its jobs: `"tool": "claude"`. That program needs an adapter, one Python file that says how to start it and how to read what it printed. Built in: claude, codex, devin, grok, hamster, opencode and subq, in `src/swarm/adapters/`. `opencode` runs any model of any provider, so a new provider usually needs only a new lane, not an adapter.

## Steps

1. Find out how your tool runs without a person: the option that takes the prompt, the one for the model, and the one that stops it from asking for permission. Run it once by hand in a git repository.
2. Make a folder for your adapters, for example `~/.config/swarm-adapters`, and set `site.adapters_dir` to it in your config.
3. Write `NAME.py` there. The file name (small letters, digits, `_`) is the name of the tool. The example below is a complete file.
4. Add a lane with `"tool": "NAME"` and `"cap": 1`.
5. Check it: `swarm config --check` reports a file that does not load, and `swarm doctor LANE` asks the tool one real question.
6. Restart the runner (`swarm restart`). It reads adapter files once, when it starts.
7. Queue one small brief with `lane: LANE` and read `out/<ID>.<LANE>.log`. A pinned lane is only a preference, so give the test lane `"keep_pins": "always"`: then no other free lane takes the brief.

A file in your folder wins over a built-in one with the same name. An adapter is code that runs with your rights: read one before you copy it from somebody else.

An adapter is a model tool (a lane's `tool`). A box provider is a different thing: it is a Python file in `src/swarm/boxes/providers/` or `sandbox.provider_dir` that runs a job in a container or on another machine (`sandbox.provider`, ssh, docker, agent37, devin). See [SANDBOXES.md](SANDBOXES.md). A tool with `delivers = True` (Hamster) has its own sandbox and does not use a box provider.

## Example: aider

```python
"""aider: edits files in the checkout and commits them."""
import re

from swarm.core.tools import Tool

SPENT = re.compile(r"^Tokens: ([\d.]+)(k?) sent,.*?([\d.]+)(k?) received\.(?: Cost: .*?\$([\d.]+) session)?", re.M)


def count(number, k):
    return int(float(number) * (1000 if k else 1))


class Aider(Tool):
    log_usage = retry_errors = needs_repo = True

    def command(self, job):
        return [job.bin, "--model", job.model, "--yes-always", "--no-check-update", "--no-pretty", "--message", job.prompt]

    def usage(self, text):
        turns = SPENT.findall(text)
        if not turns: return {}
        out = {"tokens_in": sum(count(t[0], t[1]) for t in turns), "tokens_out": sum(count(t[2], t[3]) for t in turns)}
        if turns[-1][4]: out["cost_usd"] = float(turns[-1][4])
        return out

    def failure(self, rc, text):
        return "context_full" if "exceeds the" in text and "token limit" in text else None
```

The lane, in `routing.json`:

```json
"aider": {"tool": "aider", "model": "provider/model-name", "gateway": "provider", "privacy": "any", "cap": 1, "time_limit_s": 3600, "cost": "my key"}
```

A free lane takes `lane: any` jobs and reviews by itself; [`kinds`](REFERENCE.md#kinds-and-repos) does not decide that. Compare the patterns with what your version of the tool prints.

## What you can set

Only `command()` is required. Everything else has a neutral default in `src/swarm/core/tools.py`, where each line says what it means.

The interface has a few fixed rules that `tests/test_adapters.py` checks for every adapter. Set only names that exist on `Tool`, with the same kind of value (a bool stays a bool, a method stays a method). `command()` and `ask()` return a list of non-empty strings that includes the prompt. `job.env` values are strings. A method you leave alone must return its neutral value: `{}`, `None`, `""`, `False` or `[]`. An adapter with no checkout (`checkout = False`) gets `job.diff()`, `job.public()` and the other helpers listed below; its `command()` may raise `Done`.

Facts about the tool, as class attributes:

| Attribute | Default | Set it when |
|---|---|---|
| `checkout` | `True` | `False`: it cannot read files, it only gets one prompt. Reviews then get the diff as text |
| `any_model` | `False` | it runs any provider's model through an OpenCode config. Leave it |
| `needs_model` | `True` | `False`: the lane need not name a model |
| `privacy` | all three | it must not see some repos: name the lane `privacy` values it may be used with |
| `sign_in`, `box_login` | `False` | it needs a signed-in account; that sign-in may also be done on your own server |
| `builds` | `True` | `False`: it only takes reviews |
| `any_review` | `False` | it may take a review that names another lane |
| `delivers` | `False` | it can build in its own remote sandbox and push a branch, on a lane with `sandbox: true`; this machine carries no load. Set `connected()` too |
| `needs_repo` | `False` | it cannot work outside a git repository |
| `box_overflow` | `False` | its slots are scarce: it leaves a job to a lane that can use a box |
| `program` | `""` | the program on this machine its jobs run; empty: the adapter's name (a lane's `bin` wins); `"-"`: none |
| `install` | `""` | the public command that installs the program, shown by `swarm doctor` |
| `loss` | `""` | what is off without the program; empty: "NAME lanes cannot run" |
| `diff_max` | `""` | no checkout: most bytes of diff it takes |
| `silent` | `False` | it prints nothing until the end, so silence does not mean stuck |
| `rate_wait` | `False` | a rate limit goes away if the command waits and runs again |
| `retry_errors` | `False` | a provider error deserves another try on the same lane |
| `plan_stop` | `False` | its plan can run out, and `plan_out()` can tell |
| `log_usage`, `log_exposes` | `False`, `""` | `usage()` reads the log; what the log has instead of token counts |
| `session_files` | `False` | its usage is in Claude Code's session files |
| `effort_in_model` | `False` | its model names end in the effort, like `-high` |
| `asks` | `False` | `ask()` changes nothing, so `swarm ask` may use it |

Methods:

| Method | Returns |
|---|---|
| `command(job)` | the command as a list. It runs in `job.cwd` with no input |
| `ask(job)` | the command for one question, read-only if the tool can be. Default: `command(job)` |
| `edit_files(brief, cwd)` | no checkout: the files a small edit needs, when the tool can answer with that edit |
| `connected(cwd)` | `delivers`: `True` when its sandbox can reach the repository at `cwd`, so that any fitting public build may go there first |
| `usage(text)` | what the log states: `tokens_in`, `tokens_out`, `tok_cache_read`, `tool_calls`, `tps`, `cost_usd`. Leave out what it does not state; never write 0 for unknown |
| `totals(text)` | `(dollars, tokens in, tokens out, seconds)` from one closing line, or `None` |
| `failure(rc, text)` | a short fixed label for a known failure, or `None` |
| `warning(text)` | a short label when a good run had something refused, or `""` |
| `plan_out(line)` | `True` when an error line says the plan is used up |
| `quota_marker(lane, model)` | name of a file that remembers when the plan ran out, or `""` |
| `own_boxes(lane)` | name of the sandbox service that comes with the account, or `""` |
| `quota(lane)` | percent of the plan used, or `None`. It is asked often: read a local file, never call the network |

What `job` holds:

- `bin`: the program, from the lane's `bin` or the name of the tool. `lane`: the lane's config, for your own keys too.
- `id`, `cwd`, `prompt` (the full text to send), `brief` (the text as queued), `opts` (its headers), `review` (a review job), `build` (the job is to change code, not to answer), `limit` in seconds.
- `env`: a dict; add variables to it. `model`: set it when you choose another one. `variant`, `on_box`, `json_log` (the log is JSON for a token cap).
- `batch`: when a batch run is on, `{"bin": ..., "prompt": ...}` for the batch command. `swarm`: the path of the swarm command, for adapters that call it (no checkout, `swarm ask` and `doctor`).
- For a tool without a checkout: `diff()` (text, or `None`), `diff_over()`, `no_diff()`, `skip()`, `framed(text)`, `review_rules`, `review_flag`, `public()`. `subq.py` is a short example.

To end a job without a run, raise `Done(state, detail)`, for example `Done("ok", "no-change")`.

Never put a key in the command: other users of the machine can see it. Let the tool read its own login, or put the key into `job.env`.

## How much quota is left

A tool that knows returns it from `quota()`. For a provider with an address that tells, set the lane's `meter` to one of the probes in `src/swarm/adapters/probe.py`: `prime`, `vercel`, `stencil`, `go` or `commandcode`. A lane whose `gateway` has one of these names needs no `meter`. For the rest, type in what the provider's page shows: `swarm meter LANE daily=40 weekly=12`. Without any of these the swarm runs until the provider refuses, and then waits.

`meter: browser` is off unless you set it. It starts a Claude session in your own signed-in browser to read one usage page. Read `meter.browser_permission_mode` in the [reference](REFERENCE.md) first.

## Share it

Put the same file in `src/swarm/adapters/` and add one row for it to the table in [ARCHITECTURE.md](ARCHITECTURE.md). `tests/test_adapters.py` finds it by itself and checks the interface; there, add a lane for it to `LANES` and its command line to `COMMANDS`. Run `uv run --frozen pytest -q tests/test_adapters.py tests/test_architecture.py`, then open a pull request. Leave out names of your lanes, accounts, servers and paths: those belong in the config.

A built-in adapter that brings its own helper command (as Hamster does with `swarm hamster`) adds that command to the list in `src/swarm/commands/__init__.py`; `swarm doctor` lists the programs adapters declare.
