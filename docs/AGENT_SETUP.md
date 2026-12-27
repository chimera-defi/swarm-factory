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

After cloning (step 2), `./swarm doctor` lists every outside program as found or missing, with the install command and what is off without it. `./swarm doctor --install` installs the missing needed ones and the tools of the lanes in your config (ask your user first; `--dry-run` shows the commands).

[uv](https://docs.astral.sh/uv/) is the only extra tool the swarm needs to run; [publishing a public copy](REFERENCE.md#public-copy) (`scripts/export.sh`, `swarm sync-public`) also needs [gitleaks](https://github.com/gitleaks/gitleaks). The model tool must work on its own first: run one prompt with it. `zstd` is optional for `swarm tidy` log archiving (without it old logs are kept). The first `./swarm` command needs the network: `uv` downloads the build backend (hatchling) from PyPI, and Python 3.12 if you do not have it. Nothing is downloaded later.

## 2. Install

```sh
git clone https://github.com/chimera-defi/swarm-factory swarm && cd swarm
mkdir -p ~/.config/swarm
test ! -e ~/.config/swarm/routing.json && cp examples/routing.example.json ~/.config/swarm/routing.json
```

If the last command failed, the file was already there. Stop and ask: this machine may have a swarm.

## 3. Write the config

Edit `~/.config/swarm/routing.json`:

| Key | Set it to |
|---|---|
| `lanes.local.tool`, `lanes.local.model` | The tool from step 1 and a model your user's plan covers. Add one lane per tool and model. |
| `lanes.*.gateway`, `lanes.*.cost` | The provider's name, and a short note such as `flat plan` or `free`. Both are for reports. |
| `lanes.*.privacy` | `any` lets the lane see every repo. Use `public` for a provider that may train on what it sees. |
| `lanes.*.cap` | Jobs at once on that plan. Start with 1. |
| `kinds.build`, `kinds.review`, `kinds.scan` | Your lane names, best first. `swarm ask --lane scan\|review\|plan PROMPT_FILE`, the reports and the pick of a second-try lane read them; they do not decide which lane takes a job or a review. |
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

The `site` block is for names and paths of your user's own installation: other agent sessions, a message bus, private folders. A first run needs none of it. This file is the only place for private values; never write one into the code. Every key is in [the reference](REFERENCE.md#config). Check the file with `./swarm config --check`.

## 4. Deploy

```sh
./swarm deploy HEAD
current/swarm status
```

Check: `status` prints an empty queue and your lanes.

## 5. Start the runner

It must keep running after your session ends, so give it to systemd:

```sh
systemd-run --user --unit=swarm --property=Restart=on-failure --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" run
```

Check: `systemctl --user is-active swarm` says `active`. This lasts until the machine restarts. For a permanent service, write a normal unit file with the absolute path this command expands to.

If your user wants merges without anyone asking, add a landing pass every 15 minutes:

```sh
systemd-run --user --unit=swarm-train --on-calendar='*:0/15' --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" train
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

If the job stays queued and `STATUS.tsv` says `start hold: high load`, the machine is busier than its number of cores or has under 4 GB of free memory. Wait, or raise `schedule.load_stop` and `schedule.load_resume` in the config.

Check: the row says `ok` and `commits=1`. The review `rv-first` runs next. When `status first` shows `rv=land`, run `current/swarm train`, then `git log --oneline -3` in the project. With no `landing` entry, show your user the branch `lane/first-swarm` instead.

If a job fails, `current/swarm fails` gives the cause and `current/swarm peek first` the log. If the review `rv-first` fails, the branch waits: with one lane there is no other model to ask. Test the lane with `current/swarm doctor local`, fix it, or read the branch and merge it by hand. `STUCK.md` lists jobs that ran out of attempts.

## 7. Remember it

So that later sessions use the swarm, install the skill and note where the checkout is:

```sh
mkdir -p ~/.claude/skills && cp -r skills/swarm ~/.claude/skills/     # Claude Code
mkdir -p ~/.local/bin && ln -s "$PWD/current/swarm" ~/.local/bin/swarm  # the skill runs `swarm`; ~/.local/bin must be on PATH
```

For other agents, add this to the instructions file they read, such as `AGENTS.md`, with the real path:

```text
For bulk, parallel or background work, use the swarm: read /path/to/swarm/skills/swarm/SKILL.md. The command is /path/to/swarm/current/swarm.
```

## 8. Tell your user

Say what is running, which repos it may merge into, which plans it uses, and how to stop it:

```sh
current/swarm drain                       # finish running jobs, start no more for 4 hours or until `resume`
systemctl --user stop swarm        # stop; unfinished work is saved
```

## Run the tests

Run the tests in a separate clone or worktree, not in this deployed checkout: there the test guard stops pytest writing its cache into the installation and exits 97 after the tests pass.

```sh
uv sync --frozen
uv run --frozen pytest -q
```

## Next

- [Run jobs on another server or in cloud boxes](SANDBOXES.md)
- [Everything it can do](FEATURES.md)
- [How to write a brief that works](../skills/swarm/SKILL.md)
