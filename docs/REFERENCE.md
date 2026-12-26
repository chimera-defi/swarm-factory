# Swarm Factory reference

What a daily user needs: commands, the brief format and the config file. To install, follow the [README](../README.md). For the design, read [HOW_IT_WORKS.md](HOW_IT_WORKS.md).

Run commands as `current/swarm <command>` from the swarm checkout. `current` points at the deployed release. Commands that change state refuse to run from an undeployed copy. `current/swarm <command> --help` prints every option.

## Commands

### Run the queue

| Command | What it does |
|---|---|
| `run` | The queue runner, in the foreground. Ctrl-C saves unfinished work and requeues it. |
| `drain` | Start no new jobs. Running jobs finish. It stays on until you run `resume`. |
| `resume` | Allow starts again. |
| `doctor [LANE...]` | One real model call per lane, with the exact error if it fails. This spends model usage. |
| `caps [LANE=N...]` | Show or set how many jobs each lane runs at once. |

### Queue and follow work

| Command | What it does |
|---|---|
| `lint-brief FILE` | Check a brief without queuing it. |
| `add FILE [--id ID]` | Check and queue a brief. `--replace ID` cancels that job and queues the file instead. |
| `status [ID...]` | Queue, lanes and recent results. With an ID, that job and its review verdict. `--json` for scripts, `--all` for detail. |
| `queue` | Count queued briefs by submitter, repo and lane. |
| `ls` | List jobs in `queue/`, `taken/` and `done/`, plus dropped jobs. |
| `show ID`, `edit ID`, `bump ID [N]` | Read, edit or reprioritise a queued brief. |
| `peek ID [LINES]` | Tail a job's output. |
| `wait ID... [--timeout S]` | Block until the jobs end. |
| `search WORDS` | Search the web (not swarm jobs). |
| `cancel ID --why TEXT` | Stop a job in any state, without requeuing it. |
| `drop ID --why REASON` | Close a queued brief you no longer want. `drop --help` lists the accepted reasons. |

### Land and maintain

| Command | What it does |
|---|---|
| `train [--dry]` | One landing pass: rebase, test, merge what is approved. |
| `land [ID] [--dry]` | Refresh the list of branches ready to land. With an ID, show its diff stat. It does not merge. |
| `tidy [--dry-run]` | Remove finished worktrees, scratch paths and old logs. |
| `groom [--dry-run]` | Clean the queue: drop dead briefs, merge duplicates. |
| `deploy [SHA]` | Build and smoke-test a release, then point `current` at it. Default is `main`. |
| `deploy --list`, `deploy --back` | List releases, or return to the previous one. This rolls back swarm itself, not your repos. |

### Look back

| Command | What it does |
|---|---|
| `fails [--cause C] [--limit N]` | Recent failures with cause and detail. |
| `stats [--window 24h\|7d\|all]` | Settings and their results, as JSON. |
| `sql 'SELECT ...'` | Read-only query on the telemetry database. |

## Brief format

A brief is a text file. The first two lines are `cwd:` then `lane:`. Optional header lines go directly under `lane:`. The rest is the task.

```text
cwd: /absolute/path/to/repo
lane: any
check: python3 -m pytest -q tests/test_dates.py
One change in this repo, under about 20 minutes: what to do, the one narrow test to run, what to report.
```

- `cwd` must be an existing absolute directory.
- `lane` is `any` or a lane name from your config.
- The task must be at least 20 characters. The whole brief may be up to 64 KiB.
- A queued brief that cannot be parsed moves to `queue-parked/`, with the reason in `STATUS.tsv`.

| Header | Meaning |
|---|---|
| `priority: N` | Higher runs first. Default 5. |
| `model:` | Ask for a specific model. |
| `check: CMD` | Must exit 0 before the job counts as ok. |
| `output: PATH` | An ok job must leave this file. |
| `after: ID[,ID]` | Start only once those jobs ended ok. |
| `review: none` | Queue no automatic review. The branch then counts as approved for landing. |
| `timeout: SECONDS` | Time limit for this job. |
| `parallel: no` | Run alone in its repo, even if the repo is in `repos.parallel`. |
| `worktree: NAME`, `branch: NAME` | Choose the worktree or branch name. |
| `campaign: ID` | Group related briefs. |
| `where: host\|sandbox\|sandbox-or-local` | Where to run. `sandbox` needs `run: CMD` or `lane: devin`, and a sandbox set up by you. |

## Files

Swarm keeps state in its checkout. `SWARM_ROOT` overrides the location.

| Path | Holds |
|---|---|
| `queue/`, `taken/`, `done/` | Briefs waiting, running, finished. |
| `work/<id>` | The job's git worktree. |
| `out/` | Job output logs. |
| `STATUS.tsv` | One row per job result. |
| `LANDING.md` | What the last landing passes did. |
| `STUCK.md` | Jobs given up after repeated attempts. |
| `STOP`, `DRAIN` | Flag files: stop the runner, or start no new jobs. |

## Config

The config is JSON at `~/.config/crss/routing.json`. `SWARM_ROUTING` points at another file, and `CRSS_HOME` at another directory. Start from [the example](../examples/routing.example.json).

The runner re-reads the file while running. If the live file is broken, it falls back to the newest good `routing.bak-*` backup.

Required sections are `lanes`, `kinds`, `repos`, `quota` and `schedule`.

### lanes

A lane is one way to run a model: a command line tool plus a model.

| Key | Meaning |
|---|---|
| `tool` | The command line tool, for example `opencode`, `claude` or `devin`. A `claude` lane runs `/usr/bin/claude`. |
| `model` | Model name passed to the tool. Not needed for `grok` or `subq`. |
| `gateway` | Who serves the model. |
| `privacy` | `public`, `safe` or `any`: which repos the lane may see. |
| `cap` | Jobs this lane runs at once. `0` turns it off. |
| `time_limit_s` | Time limit per job. |
| `cost` | A free-text note about what the lane costs. |
| `pinned_only` | Only briefs that name the lane may use it. |

### kinds, repos, quota, schedule

| Key | Meaning |
|---|---|
| `kinds.build`, `kinds.review`, `kinds.scan` | Lane names, best first, for `swarm ask` and reports. They do not decide which lane takes a job or a review. |
| `repos.workspace` | The directory your repos live in. |
| `repos.public`, `repos.safe`, `repos.private` | Repo names by privacy class. |
| `repos.shared_dirs` | Directories that several jobs may use at once. |
| `repos.shared_inputs` | Per project (repo top-level path): shared file and directory inputs staged once per box group, pristine between members; refused when private on a public lane, secret or escaping links. |
| `repos.parallel` | `true` or a list of repos that may run several jobs at once. They branch from the default branch. |
| `repos.unowned` | Repo names that are never built or landed. |
| `schedule.total` | Jobs running at once, across all lanes. |
| `schedule.hard_limit_s` | Upper time limit the runner applies. |

### review

Optional. Without it, each branch gets one review from any free lane.

| Key | Meaning |
|---|---|
| `count` | `1` or `2`. With `2`, both reviews must say land. |
| `other_model` | `true`: a lane does not review a branch its own model built, or one its model already reviewed. |

### landing

The example config has no `landing` block. Without one, swarm merges only into its own checkout. Add your repos:

```json
"landing": {
  "auto": ["~/workspace/project"],
  "tests": {"project": "python3 -m pytest -q"}
}
```

| Key | Meaning |
|---|---|
| `auto` | Repos whose local main swarm may merge into. |
| `tests` | Test command per repo name or path. Without one, swarm picks tests from the changed files. |
| `pr_only` | Repos that are never merged locally. Branches are prepared for you to open a pull request. |
| `local_auto` | Directories whose repos with no git remote may be merged. |
| `per_tick` | Most branches handled per repo in one pass. |
| `pass_budget_s` | Time budget for one pass. |
| `hold` | List of `{repo, owner, until, why}` entries that pause landing. |

### limits and tuning

| Key | Meaning |
|---|---|
| `limits.job_mem_max` | Memory limit for each job, for example `"4G"`. |
| `tuning.max_attempts` | Attempts before a job is listed in `STUCK.md`. |
| `tuning.default_priority` | Priority when a brief sets none. |
| `tidy.out_days` | Days to keep job logs. |
| `tidy.min_free_pct`, `tidy.work_max_gb` | Disk limits that guide clean-up. |
| `agent37.big_tree_bytes` | A tracked tree above this size (default 1 GB) ships on a vm box. |

The `site` block names your own people and paths for notifications. Keep the block from the example. An empty `site.bus` posts nothing.
