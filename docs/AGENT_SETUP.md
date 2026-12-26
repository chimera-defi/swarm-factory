# Setup, for agents

You are an AI agent and your user asked you to set up Swarm Factory. Follow the steps in order. Each has a check: do not go on until it passes. A person can follow the same steps by hand.

Ask your user before you:

- install system packages,
- put a repo in `landing.auto` (swarm may then merge into its local main),
- start jobs in a sandbox that costs money.

Never print or commit an API key.

## 1. Check the machine

```sh
uname -s                                  # Linux
systemctl --user is-system-running        # running or degraded
git --version; uv --version; python3 --version    # Python 3.12 or newer
free -m                                   # at least 4 GB available for host jobs
command -v opencode claude devin          # at least one, already signed in
```

[uv](https://docs.astral.sh/uv/) is the only extra tool. The model tool must work on its own first: run one prompt with it. `zstd` is optional for `swarm tidy` log archiving (without it old logs are kept). `uv` may fetch the pinned Python 3.12 when your `python3` is newer; below 4 GB available memory the runner holds new host jobs with `start hold: high load`.

## 2. Install

```sh
git clone https://github.com/chimera-defi/swarm-factory swarm && cd swarm
mkdir -p ~/.config/crss
cp -n examples/routing.example.json ~/.config/crss/routing.json
```

If `~/.config/crss/routing.json` was already there, stop and ask: this machine may have a swarm.

## 3. Write the config

Edit `~/.config/crss/routing.json`:

| Key | Set it to |
|---|---|
| `lanes.local.tool`, `lanes.local.model` | The tool from step 1 and a model your user's plan covers. Add one lane per tool and model. |
| `lanes.*.privacy` | `any` lets the lane see every repo. Use `public` for a provider that may train on what it sees. |
| `lanes.*.cap` | Jobs at once on that plan. Start with 1. |
| `kinds.build`, `kinds.review`, `kinds.scan` | Your lane names. |
| `review` | Optional. `{"other_model": true}` has another model review each branch; `{"count": 2}` asks for two reviews. |
| `repos.workspace` | The folder that holds your user's repos. |
| `landing` | See below. Leave it out and nothing merges into their repos. |

```json
"landing": {
  "auto": ["~/workspace/project"],
  "tests": {"project": "python3 -m pytest -q"}
}
```

`tests` is your project's own test command: install its test tool first (for a Python project, `uv add --dev pytest` and use `uv run pytest -q`). A missing tool fails the merge as `test-failed`.

Keep the `site` block as it is. Every key is in [the reference](REFERENCE.md#config).

## 4. Deploy

```sh
./swarm deploy HEAD
current/swarm status
```

Check: `status` prints an empty queue and your lanes.

## 5. Start the runner

It must keep running after your session ends, so give it to systemd:

```sh
systemd-run --user --unit=swarm --property=Restart=on-failure --working-directory="$PWD" --setenv=PATH="$PATH" "$PWD/current/swarm" run
```

Check: `systemctl --user is-active swarm` says `active`. This lasts until the machine restarts. For a permanent service, write a normal unit file with the absolute path this command expands to.

If your user wants merges without anyone asking, add a landing pass every 15 minutes:

```sh
systemd-run --user --unit=swarm-train --on-calendar='*:0/15' --working-directory="$PWD" --setenv=PATH="$PATH" "$PWD/current/swarm" train
```

## 6. Prove it with one job

Pick a small, real change in a repo your user named. Save it as `first.md`, with the full path in `cwd`:

```text
cwd: /absolute/path/to/project
lane: any
One small change: what to do, the one narrow test to run, what to report.
```

```sh
current/swarm lint-brief first.md
current/swarm add first.md
current/swarm wait first --timeout 1800
current/swarm status first
```

Check: the row says `ok` and `commits=1`. The review `rv-first` runs next. When `status first` shows `rv=land`, run `current/swarm train`, then `git log --oneline -3` in the project. With no `landing` entry, show your user the branch `lane/first-swarm` instead.

If a job fails, `current/swarm fails` gives the cause and `current/swarm peek first` the log.

## 7. Remember it

So that later sessions use the swarm, install the skill and note where the checkout is:

```sh
mkdir -p ~/.claude/skills && cp -r skills/swarm ~/.claude/skills/     # Claude Code
```

For other agents, add this to the instructions file they read, such as `AGENTS.md`, with the real path:

```text
For bulk, parallel or background work, use the swarm: read /path/to/swarm/skills/swarm/SKILL.md. The command is /path/to/swarm/current/swarm.
```

## 8. Tell your user

Say what is running, which repos it may merge into, which plans it uses, and how to stop it:

```sh
current/swarm drain                       # finish running jobs, start no more
systemctl --user stop swarm        # stop; unfinished work is saved
```

## Next

- [Run jobs on another server or in cloud boxes](SANDBOXES.md)
- [Everything it can do](FEATURES.md)
- [How to write a brief that works](../skills/swarm/SKILL.md)
