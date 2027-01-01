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
loginctl show-user "$USER" -p Linger      # wanted or yes; needed for the service and timers
git --version; uv --version; python3 --version    # Python 3.12 or newer
free -m                                   # at least 4 GB available for host jobs
command -v opencode claude devin          # at least one, already signed in
```

The swarm needs git, [uv](https://docs.astral.sh/uv/), Python 3.12 or newer, and a working systemd user session (`systemd-run --user`). Linger lets jobs and timers keep running when you log out; without a systemd user session jobs get no memory cap or timer, and `swarm deploy` is refused. After cloning (step 2), `./swarm doctor` lists every outside program as found or missing, with the install command and what is off without it. `./swarm doctor --install` installs the missing needed ones and the tools of the lanes in your config (ask your user first; `--dry-run` shows the commands).

[Publishing a public copy](REFERENCE.md#public-copy) (`scripts/export.sh`, `swarm sync-public`) also needs [gitleaks](https://github.com/gitleaks/gitleaks). The model tool must work on its own first: run one prompt with it. `zstd` is optional for `swarm tidy` log archiving (without it old logs are kept). The first `./swarm` command needs the network: `uv` downloads the build backend (hatchling) from PyPI, and Python 3.12 if you do not have it. Nothing is downloaded later.

## 2. Install

Fixes land on `main` and reach the public repo through `swarm sync-public`. Install from the latest public snapshot (`HEAD` after cloning).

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

Optional: `verify.preflight` runs fast checks on a job's diff before its review is queued (syntax, secrets, stray reports, declared paths). It is off by default; `"shadow"` records only, `"enforce"` allows one repair turn, then holds the review. See [the reference](REFERENCE.md#config).

The `site` block is for names and paths of your user's own installation: other agent sessions, a message bus, private folders. A first run needs none of it. This file is the only place for private values; never write one into the code. Every key is in [the reference](REFERENCE.md#config). Check the file with `./swarm config --check`.

## 4. Deploy

```sh
./swarm deploy HEAD
current/swarm status
```

Check: `status` prints an empty queue and your lanes.

### Stay on a stable version

`swarm sync-public` publishes a snapshot only after the export scan and the configured tests pass. From the public checkout, use `./swarm` for the commands below if `swarm` is not on your path.

- To pin a version, save its commit ID with `git rev-parse HEAD`. Run `swarm deploy SHA` with that ID, then plain `swarm restart` (never `--now`: it kills running jobs). The release stays on that commit until another deploy.
- To update from local `main`, run `git pull --ff-only`, `swarm deploy`, then plain `swarm restart` once after the batch of merges; several releases close together share one restart, and the plain restart waits for running jobs to finish (up to `schedule.drain_limit_s`) before restarting. Deploy defaults to `main`.
- To return to the previous release, run `swarm deploy --back`, then plain `swarm restart`. Check the active release with `swarm deploy --list`.

See [config keys](REFERENCE.md#config) and [brief headers](REFERENCE.md#brief-format) in the reference.

## 5. Start the runner

It must keep running after your session ends, so give it to systemd:

```sh
systemd-run --user --unit=swarm --property=Restart=on-failure --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" run
```

Check: `systemctl --user is-active swarm` says `active`. This is a transient unit: it lasts until the machine restarts. For a service that starts at login, write a unit file such as `~/.config/systemd/user/swarm.service` with `WorkingDirectory=` (this checkout), `Environment=PATH=...`, optional `Environment=SWARM_ROUTING=...`, `ExecStart=<this checkout>/current/swarm run` and `Restart=on-failure`, then run `systemctl --user enable --now swarm.service`.

If your user wants merges without anyone asking, add a landing pass every 15 minutes:

```sh
systemd-run --user --unit=swarm-train --on-calendar='*:0/15' --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" train
```

This timer is transient too. For a permanent timer, use a `swarm-train.service` unit with `ExecStart=<this checkout>/current/swarm train` and a `swarm-train.timer` unit with `OnCalendar=*:0/15`, then `systemctl --user enable --now swarm-train.timer`.

From the same checkout, schedule maintenance and status updates every 30 minutes and lane cap tuning hourly. These example schedules use the same transient unit pattern as the landing pass.

```sh
systemd-run --user --unit=swarm-tick --on-calendar='*:0/30' --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" tick
systemd-run --user --unit=swarm-tune --on-calendar='hourly' --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" tune
```

**Optional public sync.** If you want to publish changes from `main`, set up [the public copy](REFERENCE.md#public-copy) and its `export.remote` first. This example checks for changes daily.

```sh
systemd-run --user --unit=swarm-public-sync --on-calendar='daily' --working-directory="$PWD" --setenv=PATH="$PATH" --setenv=SWARM_ROUTING="$SWARM_ROUTING" "$PWD/current/swarm" sync-public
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
systemctl --user stop swarm               # stop the runner; unfinished work is saved
# Stop the timers you started
systemctl --user stop swarm-train.timer swarm-train.service
systemctl --user stop swarm-tick.timer swarm-tick.service
systemctl --user stop swarm-tune.timer swarm-tune.service
systemctl --user stop swarm-public-sync.timer swarm-public-sync.service
```

## Daily checks for the owner agent

Run these commands from the checkout after the first tick collects telemetry.

A managing agent is a standard part of running a swarm: give one agent this job. It starts each wake from `./swarm top` and works down the screen, stops first.

| Command | What to check |
|---|---|
| `./swarm top` | What is stopped, then slots, lanes and quota, servers, landing, backfill and evals on one screen. |
| `./swarm status` | Look for a growing queue, idle lanes and recurring faults. |
| `./swarm stats` | Compare completed and waiting jobs over the last 24 hours. |
| `./swarm feedback` | Review open and dropped reports. |
| `./swarm fails` | Group recent failures by cause and blame. Keep example job IDs. |

With the timers in step 5, tick updates `STATUS_NOW.md` and runs housekeeping. Tune checks spending and proposes lane cap changes. Set `rebalance.live` to apply those changes. Train tests branches, checks reviews and merges eligible work.

When a fault repeats, check for an open fix first. With `feedback` in `ops.addons`, tick can queue a `fixf-` brief for three or more `fix-swarm` failures of one cause in 24 hours. If no brief exists, submit one with the job IDs, a reproduction and a regression test. After landing, check the next day's failures. The feedback loop marks the fix effective when the count falls by at least half.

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
