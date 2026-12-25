# How Swarm Factory works

Swarm is a queue of text files, a runner that starts AI coding tools on them, and a landing pass that merges the results. Git branches and worktrees keep jobs apart.

## The life of a brief

```mermaid
flowchart TD
    add["swarm add: check the brief"] --> queue["queue/"]
    queue --> claim{"runner: lane free?"}
    claim -->|"no"| queue
    claim -->|"yes"| taken["taken/ plus a git worktree on lane/ID-swarm"]
    taken --> agent["a coding tool works on the task"]
    agent -->|"time limit or restart"| cont["save work, requeue as ID-cont"]
    cont --> queue
    cont -->|"too many attempts"| stuck["STUCK.md"]
    agent -->|"failed"| failed["row in STATUS.tsv"]
    agent -->|"ok with a code change"| review["queue review brief rv-ID"]
    review --> verdict["VERDICT: land or drop"]
    verdict --> train["landing pass"]
```

1. `swarm add` checks the headers and writes the brief to `queue/`.
2. The runner gives it to a lane that has a free slot and may see that repo. By default only one build job runs per repo.
3. The job gets its own worktree under `work/` and a branch, `lane/<id>-swarm`. A brief in a directory that is not a git repo runs in place, with no branch and no review.
4. The tool's output goes to `out/`. One result row goes to `STATUS.tsv`.
5. A successful job with a real change gets a review brief, `rv-<id>`. The review is another model run. It ends with `VERDICT: land` or `VERDICT: drop`.

Branches that only change report or notes files are not reviewed. A brief with `review: none` skips review, and its branch counts as approved.

## The modules

The code is in `src/swarm`. An arrow means "imports from".

```mermaid
flowchart LR
    entry["entry scripts and cli"]
    core["core: queue, runner, worktrees, reviews, landing"]
    boxes["boxes: remote sandboxes"]
    addons["addons: reports, feedback, views"]
    adapters["adapters: usage and quota readings"]
    entry --> core
    entry --> boxes
    entry --> addons
    entry --> adapters
    core --> boxes
    boxes --> core
    addons --> core
    addons --> boxes
    adapters --> core
```

- **core** holds the queue, the scheduler, job execution, reviews, config and state. The landing pass is in `core/landing`.
- **boxes** runs a job, or a test command, in a remote sandbox. It is optional.
- **addons** builds reports and feedback views.
- **adapters** reads how much model quota is left, so lanes can pause.
- **entry scripts** (`swarm`, `run.py`, `merge_train.py`, `ops_loop.py` and others) wire the modules together.

## The landing pass

`swarm train` runs one pass. The runner does not merge. Run the pass by hand or on a timer of your own.

```mermaid
flowchart TD
    ready["finished branches"] --> up["rebase onto main in a separate worktree"]
    up -->|"conflict"| resolve["queue one resolver brief, else park"]
    up --> gates{"gates: has the commits, changes something, does not undo main"}
    gates -->|"refused"| keep["branch kept, main untouched"]
    gates --> test{"tests pass?"}
    test -->|"no"| keep
    test -->|"yes"| approved{"approved?"}
    approved -->|"no"| waitrv["tested, awaiting review"]
    approved -->|"yes"| auto{"repo in landing.auto?"}
    auto -->|"no"| pr["tested, ready for owner PR"]
    auto -->|"yes"| merge["git merge --no-ff into local main"]
```

**Rebase.** The pass works on a copy, `lane/<id>-train`. A branch that would delete much of a file main still has is sent back to be rebased.

**Test.** The pass runs the command in `landing.tests` for that repo. Without one, it picks tests from the changed files, or falls back to syntax and whitespace checks. Set a test command for any repo you care about.

**Review.** Merging needs a `land` verdict, unless the branch needs no review. The review branch's fix commits are applied before testing.

**Merge.** The merge happens only if main has not moved and no changed file has uncommitted edits. It is a visible merge commit, and the branch is kept. The pass does not push.

**Conflicts.** A model is asked once to resolve a conflict. Its output goes through the same gates and tests.

**Failure and rollback.** A failed test or merge leaves main as it was. A failed merge is aborted. The reason is written to `LANDING.md`. There is no automatic revert of a merge that already happened: use `git revert` yourself. `swarm deploy --back` rolls back swarm's own release, not your repos.

The pass also turns on git's `rerere` in the repos it handles, and may add merge-driver lines to `.git/info/attributes`.

## Releases

The runner does not run from your working copy. `swarm deploy` builds a release under `releases/`, smoke-tests it, and points `current` at it.
