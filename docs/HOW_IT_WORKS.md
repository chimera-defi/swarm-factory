# How Swarm Factory works

Swarm is a queue of text files, a runner that starts AI coding tools on them, and a landing pass that merges the results. Git branches and worktrees keep jobs apart.

## The life of a brief

<picture><source media="(prefers-color-scheme: dark)" srcset="images/life-of-brief-dark.png"><img alt="Life of a brief: swarm add checks it and puts it in queue/; when a lane is free it moves to taken/ with its own git worktree and a coding tool works on it; a failure is logged in STATUS.tsv, and a time limit or restart saves the work and queues it again; a successful code change gets a review brief with a verdict of land, fix or drop, then goes to the landing pass." src="images/life-of-brief-light.png" width="460"></picture>

1. `swarm add` checks the headers and writes the brief to `queue/`.
2. The runner gives it to a lane that has a free slot and may see that repo. By default only one build job runs per repo.
3. The job gets its own worktree under `work/` and a branch, `lane/<id>-swarm`. A brief in a directory that is not a git repo runs in place, with no branch and no review.
4. The tool's output goes to `out/`. One result row goes to `STATUS.tsv`.
5. A successful job with a real change gets a review brief, `rv-<id>`. The review is another model run. It ends with `VERDICT: land`, `fix` or `drop`; only `land` lets the branch merge, while `fix` and `drop` hold it back.

Branches that only change report or notes files are not reviewed. A brief with `review: none` skips review, and its branch counts as approved.

## The modules

The code is in `src/swarm`. An arrow means "imports from".

<picture><source media="(prefers-color-scheme: dark)" srcset="images/modules-dark.png"><img alt="Which modules import which: entry scripts and cli import adapters, addons, core and boxes; adapters import core; addons import core and boxes; core and boxes import each other." src="images/modules-light.png" width="468"></picture>

- **core** holds the queue, the scheduler, job execution, reviews, config and state. The landing pass is in `core/landing`.
- **boxes** runs a job, or a test command, in a local container (Docker or rootless Podman) or a remote sandbox: your own SSH server, Agent37, Devin cloud or Hamster's delivery sandbox, plus providers loaded from `sandbox.provider_dir` (see `boxes/providers/{docker,ssh,agent37,devin}.py` and `boxes/hamster.py`). It is optional.
- **addons** builds reports, feedback views and operator duties.
- **adapters** builds the command for each coding tool (claude, codex, devin, grok, hamster, opencode, subq) and reads its output, usage and quota, so lanes can pause.
- **entry points**: `swarm` at the root calls `src/swarm/cli.py`, and `src/swarm/app.py` wires the modules together.

## The landing pass

`swarm train` runs one pass. The runner does not merge. Run the pass by hand or on a timer of your own.

<picture><source media="(prefers-color-scheme: dark)" srcset="images/landing-pass-dark.png"><img alt="The landing pass: each finished branch is rebased onto main, checked by gates, tested, checked for approval and for a repo listed in landing.auto, then merged into local main with git merge --no-ff; a conflict queues one resolver brief or parks the branch, and any failed step leaves main untouched." src="images/landing-pass-light.png" width="460"></picture>

**Rebase.** The pass works on a copy, `lane/<id>-train`. A branch that would delete much of a file main still has is sent back to be rebased.

**Test.** The pass runs the command in `landing.tests` for that repo. Without one, it picks tests from the changed files, or falls back to syntax and whitespace checks. Set a test command for any repo you care about.

**Review.** Merging needs a `land` verdict, unless the branch needs no review. The review branch's fix commits are applied before testing.

**Merge.** The merge happens only if main has not moved and no changed file has uncommitted edits. It is a visible merge commit, and the branch is kept. The pass does not push.

**Conflicts.** A model is asked once to resolve a conflict. Its output goes through the same gates and tests.

**Failure and rollback.** A failed test or merge leaves main as it was. A failed merge is aborted. The reason is written to `LANDING.md`. There is no automatic revert of a merge that already happened: use `git revert` yourself. `swarm deploy --back` rolls back swarm's own release, not your repos.

The pass also turns on git's `rerere` in the repos it handles, and may add merge-driver lines to `.git/info/attributes`.

## Releases

The runner does not run from your working copy. `swarm deploy` builds a release under `releases/`, smoke-tests it, and points `current` at it.

Releases live only under `releases/`; swarm creates no git tags. To mark a version, tag the commit yourself (`git tag vX.Y`) and deploy that commit by sha with `swarm deploy SHA` when you want to pin it.
