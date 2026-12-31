<p align="center">
<picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/banner-dark.png"><img alt="Swarm Factory. Your agents hand it work. It runs, reviews and merges it." src="docs/images/banner-light.png" width="100%"></picture>
</p>

<p align="center">
<a href="LICENSE"><img alt="licence: MIT" src="https://img.shields.io/badge/licence-MIT-2ea44f?style=flat-square"></a>
<img alt="python: 3.12+" src="https://img.shields.io/badge/python-3.12%2B-3776ab?style=flat-square&logo=python&logoColor=white">
<img alt="runtime dependencies: none" src="https://img.shields.io/badge/runtime%20dependencies-none-2ea44f?style=flat-square">
<img alt="platform: Linux + systemd" src="https://img.shields.io/badge/platform-Linux%20%2B%20systemd-555555?style=flat-square&logo=linux&logoColor=white">
<img alt="made for: AI agents" src="https://img.shields.io/badge/made%20for-AI%20agents-8250df?style=flat-square">
</p>

<p align="center">
<a href="#-quick-start-give-your-agent-this">Quick start</a> ·
<a href="#-what-it-does">Features</a> ·
<a href="#-where-jobs-run">Where jobs run</a> ·
<a href="#-what-we-got-out-of-it">Results</a> ·
<a href="#%EF%B8%8F-choices-you-can-change">Options</a> ·
<a href="#-docs">Docs</a>
</p>

Swarm Factory is a work queue for AI coding agents. Your agent writes a short brief for each piece of work and goes on with its day. The swarm runs each brief on whichever model plan has room, on your machine or in a sandbox, has a model review the result, runs your tests and merges what passes.

You talk to your agent. Your agent talks to the swarm. The command is `swarm`.

## 📦 Install

```sh
git clone https://github.com/chimera-defi/swarm-factory swarm && cd swarm
./swarm init                  # config from the example (never overwritten), queue/out/work dirs, what is missing, next command
./swarm doctor                # every outside program: found, or missing with its install command and what is off without it
./swarm doctor --install      # install the missing needed ones and those of your configured lanes (--dry-run shows them, --all takes every one)
./swarm deploy HEAD           # link current to this release
```

`./swarm deploy` needs Linux with a working systemd user session (`systemd-run --user`); without one it refuses. `loginctl enable-linger "$USER"` lets jobs and timers keep running after you log out. `doctor` needs only Python 3.12 or newer.

## 🚀 Quick start: give your agent this

Paste this into Claude Code, Codex, OpenCode or any agent that can run shell commands on your Linux machine:

```text
Set up Swarm Factory on this machine.
Clone https://github.com/chimera-defi/swarm-factory, read docs/AGENT_SETUP.md
and follow it step by step. Ask me which repos it may merge into.
When it works, use it for work you can split up or run in the background.
```

The agent checks the machine, writes the config, runs one small test job and shows you the merged result. After that, ask for things the way you always do:

> *"Use the swarm to add tests for the parser, fix the three open bugs and update the docs. Tell me when it is merged."*

<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/agent-flow-dark.png"><img alt="You talk to your agent; it writes briefs, calls swarm add and keeps working while swarm runs many jobs in parallel; swarm train merges the reviewed and tested branches, and your agent reads swarm status and reports back to you." src="docs/images/agent-flow-light.png" width="360"></picture></p>

Prefer to do it by hand? The same steps are in [the setup page](docs/AGENT_SETUP.md).

## 🎬 See it run

![Terminal recording: install, queue one job, review it, merge it](docs/demo.gif)

This goes from a clean install to a merged branch. A small script plays the model in it, so it shows the pipeline, not a model's coding skill. Waits are cut to two seconds; the full run took about a minute.

## 🖼️ The screens

![Swarm observatory web page in its dark theme: queue funnel, landing train, disk, lane health, recent jobs and recent events](docs/images/ui-dark.png)

`swarm ui` serves this read-only local web page (dark theme only) with the queue funnel, landing train, disk, lane health, recent jobs and live events; run `swarm ui` and open http://127.0.0.1:8765.

![swarm top output: stops, running jobs, pulse, lanes, servers, landing, backfill and evals on one terminal screen](docs/images/top.png)

`swarm top` prints the whole swarm on one terminal screen, stops first, with running jobs, pulse, lanes, servers, landing, backfill and evals; run `swarm top`.

## ✨ What it does

| | |
|---|---|
| 📥 **Queue** | Plain text briefs with priorities, dependencies, checks and time limits. Bad briefs are caught before they cost anything. |
| 🔀 **Many tools, many plans** | A lane is one coding tool plus one model. Each has its own job limit, quota windows and privacy class. When a plan runs out, work moves to the next. |
| 🖥️ **Runs where there is room** | This machine, a local container (Docker or rootless Podman), your own server over SSH, Agent37 or Devin cloud boxes, Hamster's delivery sandbox or a custom provider. |
| 🌿 **Clean branches** | Every job gets its own git worktree and branch. Your checkout is never edited. |
| 🔍 **Review** | A model reviews each branch before it can merge. Add a second reviewer or a different model if you want. |
| 🚂 **Merge train** | Rebases, runs your tests, resolves conflicts, checks for secrets and merges into the repos you allow. |
| 🩹 **Recovery** | Jobs cut off by a time limit or a restart save their work and carry on. Repeat failures are listed with their cause. |
| 📊 **Telemetry** | Every job's model, time, tokens, cost and result goes into a local database your agent can query. |
| 🧹 **Clean-up** | Finished worktrees, old logs and duplicate briefs are removed for you. |

[The full feature list](docs/FEATURES.md) has every feature and how to turn it on.

## 🧭 How it works

<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.png"><img alt="Overview, top to bottom: you or your agent write brief files; swarm add puts them in a queue; lanes (a coding tool plus a model plan) work on their own git branches, on this machine, in a local container, on your own server over SSH, in a cloud box or in Hamster's sandbox; a model reviews each branch and tests run; branches that pass are merged into local main in repos you allow, and the rest are kept for you." src="docs/images/overview-light.png" width="380"></picture></p>

A brief is a text file:

```text
cwd: /absolute/path/to/project
lane: any
check: python3 -m pytest -q tests/test_slugify.py
Add slugify(text) to text_utils.py: lower case, words joined by "-", no leading or trailing "-".
Add tests/test_slugify.py with three cases. Report the commit.
```

Your agent, or you, then runs:

```sh
current/swarm add slugify.md       # queue it
current/swarm top                  # everything on one screen, stops first
current/swarm status slugify       # the result and the review verdict
current/swarm train                # test and merge what was approved
```

The work is on `lane/slugify-swarm` until it merges into your local main with a merge commit. Nothing is pushed. [This example from start to merge](examples/slugify/README.md), [sample briefs](examples/briefs/README.md) and [the design, step by step](docs/HOW_IT_WORKS.md).

## 📦 Where jobs run

<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/where-jobs-run-dark.png"><img alt="Where a job runs: it stays on this machine if the brief says where: host or needs files only this machine has, or if there is no reason to move it; otherwise it goes to your own server over SSH when a slot is free, else to an on-demand cloud box, and back to this machine if no box is free. The setting sandbox.provider can name local containers or your own provider instead, and a Hamster lane can build in Hamster's own sandbox." src="docs/images/where-jobs-run-light.png" width="400"></picture></p>

| Place | Good for | You pay |
|---|---|---|
| **This machine** | The default, and jobs that need local files. A worktree keeps changes apart but is not a sandbox | Nothing extra |
| **Local container**, Docker or rootless Podman | Isolation on this machine. Each job gets its own container with memory, CPU and PID limits, removed afterwards (`examples/docker/Dockerfile`, `sandbox.docker.*`) | Nothing extra |
| **Your own server over SSH** | A steady load. Each job gets its own locked-down user, wiped afterwards | The flat server price |
| **Agent37 boxes** | Bursts. Rented when needed, reused, deleted when idle | By use |
| **Devin's cloud** | Long jobs and browser work | Your Devin plan |
| **Hamster** (bundled provider + sandbox) | A hosted model lane that can build in its own delivery sandbox when `lanes.<name>.sandbox` is true (or `swarm hamster --sandbox`), for public repos and briefs | Hamster balance |
| **Your own provider** | A single Python file in `sandbox.provider_dir`, listed in `sandbox.provider` | Whatever it uses |

Name the repos that must never go to your server. For the cloud boxes, the lane's privacy class decides what may go there. [How to set up each one](docs/SANDBOXES.md), with a [setup script for a fresh server](examples/ssh-server/README.md).

## 📈 What we got out of it

We built this to spend less of our main agent's time and quota on work that cheaper plans can do. It has been running our own work every day. From its telemetry for 17 to 25 December 2026:

| | |
|---|---|
| **9,570** | model runs, about 6,000 of them work and 3,560 reviews |
| **1,200+** | branches merged with git proof since 22 December |
| **16** | model providers used, through 22 lanes |
| **8 min** | median time for a job that succeeded |
| **1 in 5** | reviewed branches held back by the reviewer |
| **482** | jobs that were cut off, resumed and finished |
| **87%** | of runs in boxes succeeded, against 71% on the main machine (not the same mix of jobs) |

Your numbers will depend on your plans, your repos and how well the briefs are written. `current/swarm pulse` shows them.

## 🎛️ Choices you can change

These are our defaults. Each one is a setting.

| Out of the box | You can also |
|---|---|
| One review per branch | Ask for two. Both must say land before anything merges (`"review": {"count": 2}`) |
| Any free lane reviews | Have a different model review than the one that built it (`"review": {"other_model": true}`) |
| Jobs run on this machine | Send them to your own server or cloud boxes, for everything or only when it is busy |
| Merges into local main, only in repos you list | Keep branches for a pull request instead (`landing.pr_only`) |
| You or your agent run `swarm train` | Run it from a timer. The setup page has the command |
| One build job per repo at a time | Let several run side by side (`repos.parallel`) |
| Every branch is reviewed | Skip it for small text changes (`review: none`) |

[Exact settings for each](docs/FEATURES.md#choices-you-can-change). Everything about your installation is in one file, `~/.config/swarm/routing.json`. `SWARM_ROUTING` names another file and `SWARM_ROOT` another state folder.

## ⚠️ Know before you run it

- **Agents run unattended with wide permissions.** On this machine they run as your user, and a git worktree is not a sandbox. Use a sandbox, or a machine or account where that is fine, and only queue repos you trust.
- **A model review can miss bugs.** Your tests are the other half. Give each repo a test command.
- **Undoing a merge is up to you.** Every merge is a normal merge commit, so `git revert -m 1` works.
- **Every job, review and conflict fix uses your plans.** `limits.job_mem_max` and `schedule.total` keep it inside your hardware.
- **Linux with systemd only**, for now.

## 🧪 Run the tests

```sh
uv sync --frozen
uv run --frozen pytest -q
```

Name one test file on the command line while you work, for example `uv run --frozen pytest -q tests/test_land_share.py`. The rest of the suite checks the landing, sandbox and CLI paths in temporary directories. Run the tests in an undeployed clone or worktree, not in the deployed checkout: there the test guard stops pytest writing its cache into the installation and exits 97 after the tests pass. [CONTRIBUTING.md](CONTRIBUTING.md) says how to send a change, [SECURITY.md](SECURITY.md) how to report a leak or a hole.

## 📚 Docs

| Page | For |
|---|---|
| [Agent setup](docs/AGENT_SETUP.md) | Your agent, on day one |
| [Agent skill](skills/swarm/SKILL.md) | Your agent, every day: how to brief well and not waste quota |
| [Features](docs/FEATURES.md) | Everything it does |
| [Sandboxes and servers](docs/SANDBOXES.md) | Running jobs somewhere else |
| [Add a tool](docs/ADAPTERS.md) | Running a program the swarm does not know yet |
| [How it works](docs/HOW_IT_WORKS.md) | The life of a brief |
| [Reference](docs/REFERENCE.md) | Commands, brief headers, config keys |
| [Architecture](docs/ARCHITECTURE.md) | Working on the code |

## Licence

[MIT](LICENSE)
