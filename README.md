# Swarm Factory

Swarm Factory queues coding jobs, runs them on whichever model plans you have, reviews the result and merges it. Each job gets its own git branch, run by the AI coding tools on your machine, and only branches that pass review and tests merge into the repos you allow.

The command is `swarm`.

![Terminal recording: install, queue one job, review it, merge it](docs/demo.gif)

The recording runs from a clean install to a merged branch. A small script plays the model in it, so it shows the pipeline, not a model's coding skill. Waits are cut to two seconds; the full run took about a minute.

## Why use it

- **Queue work and walk away.** Write a short text file for each job. The runner starts jobs as slots free up.
- **Use several tools and plans.** Each "lane" is one command line tool plus one model, with its own limit on parallel jobs.
- **Keep your main branch clean.** Each job works in its own git worktree, on its own branch.
- **Check before merging.** A second model run reviews the diff, tests run, and only then can a branch merge.
- **Lose less work.** Jobs that hit a time limit or a restart save their progress and are queued again.

## Five-minute start

The five minutes assume your model tool is already installed and signed in.

Needs Linux with a systemd user session, git, [uv](https://docs.astral.sh/uv/), Python 3.12+ and at least one model command line tool (the example uses `opencode`).
1. `git clone https://github.com/chimera-defi/swarm-factory swarm && cd swarm`
2. `mkdir -p ~/.config/crss && cp examples/routing.example.json ~/.config/crss/routing.json`, then edit: the lane's `model`, `repos.workspace`, and `site` (your own names and paths; keep the block, an empty `bus` posts nothing).
3. `./swarm deploy HEAD` builds a release and the state folders.
4. `current/swarm add brief.md`, run `python3 current/run.py` (keep it running), and read `current/swarm status`. The result is branch `lane/<id>-swarm` in the brief's repo.

A brief looks like this. Save it as `brief.md`:

```text
cwd: /absolute/path/to/repo
lane: any
One change in this repo, under about 20 minutes: what to do, the one narrow test to run, what to report.
```

`current/swarm lint-brief brief.md` checks it without queuing it.

## Worked example

This example is illustrative. It uses a repo at `~/workspace/project`, so change the paths to yours. In a brief, `cwd` must be the full path.

**1. Allow swarm to merge into the repo.** Add this to `~/.config/crss/routing.json`. Without it, branches are tested but left for you to merge.

```json
"landing": {
  "auto": ["~/workspace/project"],
  "tests": {"project": "python3 -m pytest -q"}
}
```

**2. Brief in.** Save `slugify.md`:

```text
cwd: /absolute/path/to/project
lane: any
check: python3 -m pytest -q tests/test_slugify.py
Add slugify(text) to text_utils.py: lower case, words joined by "-", no leading or trailing "-".
Add tests/test_slugify.py with three cases. Report the commit.
```

**3. Queue and run.**

```sh
current/swarm add slugify.md       # queued slugify
python3 current/run.py             # in its own terminal
current/swarm wait slugify
current/swarm status slugify       # the job's row and its review verdict
```

The job's commits are on `lane/slugify-swarm`. Swarm then queues `rv-slugify`, a review that ends with `VERDICT: land` or `VERDICT: drop`.

**4. Reviewed branch out.** Once the review is done:

```sh
current/swarm train
```

The pass rebases the branch, runs your tests and, on a `land` verdict, merges it into local main with a merge commit. It does not push. Read `LANDING.md` for what happened.

More: [sample briefs](examples/briefs/README.md), [this example run from a clean install](examples/slugify/README.md) and [a sample config](examples/routing.example.json).

## How it works

```mermaid
flowchart LR
    brief["brief file"] --> queue["queue"]
    queue --> runner["runner picks a lane"]
    runner --> job["coding tool works in a git worktree"]
    job --> review["model review"]
    review --> train["rebase and test"]
    train -->|"approved, repo allowed"| main["merged into local main"]
    train -->|"anything else"| branch["branch kept for you"]
```

The [design page](docs/HOW_IT_WORKS.md) follows a brief through each step.

## What it costs to run

- **Model usage.** Every job is a model run. So is every review, and every merge conflict it tries to resolve. They draw on your own API accounts or plans.
- **Hardware.** One Linux machine. Each job runs a coding tool plus whatever builds and tests it starts. Set a memory limit per job (`limits.job_mem_max`) and a total number of jobs (`schedule.total`) to fit it.
- **Disk.** Each job gets its own worktree. `current/swarm tidy --dry-run` shows what clean-up would remove.

Swarm itself has no runtime Python dependencies.

## Limits

- **Agents run unattended with wide permissions.** Swarm starts the tools in their auto-approve modes, on your machine, as your user. A git worktree is not a sandbox. Use a machine or account where that is acceptable, and only queue briefs and repos you trust.
- **Review is a model too.** It can miss bugs. With one lane, the same model writes and reviews. Swarm does not guarantee that a different model reviews.
- **No automatic revert.** A failed test leaves main alone, but undoing a merge is up to you.
- **A model may write conflict fixes.** They go through the same gates and tests.
- **Linux with systemd only.**
- **The runner does not merge.** Run `swarm train` yourself or from your own timer. No timer files are included.
- **One build job per repo at a time**, unless you list the repo in `repos.parallel`.
- **Small jobs work best.** Aim for about 20 minutes each.

## Docs

- [How it works](docs/HOW_IT_WORKS.md): life of a brief, modules, landing pass.
- [Reference](docs/REFERENCE.md): commands, brief format, config keys.

## Licence

[MIT](LICENSE).
