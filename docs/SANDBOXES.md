# Where jobs can run

A job runs in a git worktree on this machine unless you set up somewhere else. A worktree keeps file
changes apart, but it is not a sandbox. Boxes give you isolation and take load off your machine.

| Where | What it is | Isolation | You pay for | Turn it on | Limits |
|---|---|---|---|---|---|
| This machine | a worktree per job | none: same user, same files | nothing extra | default | `schedule.host_jobs` jobs (default: half your cores) |
| Your own server | a throwaway Linux user per job, over SSH | user, disk, /tmp, network rules; shared kernel | your server | `sandbox.ssh.host` | `slots` (default 1) |
| Agent37 | boxes made on demand | a separate box; reused between jobs | usage, from a prepaid balance | key file | `pool_max` (default 4), 2 CPU, 4 GB memory, 12 GB disk |
| Devin cloud | a Devin sandbox | a separate machine, reused | your Devin plan | `devin` CLI and `host_repo` | one job at a time, 3 MB upload, no git history |
| Hamster | a hosted model lane, not a box | the job's tools do not run on your machine | Hamster balance | a lane with `"tool": "hamster"` | text in, text or edit blocks out |

## Which box is picked

A brief can ask for a box:

    where: sandbox            # box only; never falls back to this machine
    where: sandbox-or-local   # box first, this machine if the box fails
    run: pytest -q            # the command to run there (needed unless lane: devin)

`where: host` pins a job to this machine. The pin may be dropped if nothing in the brief needs this machine.

For a `where:` box job:

1. Your SSH server, if it is reachable, the repo is allowed and the brief is not private.
2. Agent37, if it has a key and balance.
3. Devin, only for `lane: devin`, and only if you list `devin` in `sandbox.provider`. For other lanes the list is not used. It takes the names `ssh`, `agent37` and `devin`.

A box job gets a second try on a fresh box. Once your command has started, no other provider runs it again.

## When a job moves off this machine by itself

Only lanes that run through `opencode` move by themselves. The first of these that is true moves the job:

- the lane is marked `boxes_only`
- load is above `tick.offload_load`, or above cores times `tick.offload_load_frac` (0.5)
- this machine already runs `tick.offload_jobs` jobs (5), or its job limit if lower
- the job is heavy: files in the repo above `tick.offload_big_bytes` (default `heavy_bytes`, 10 MB), a brief that
  runs tests or builds, or an earlier run that took longer than `tick.offload_heavy_s` (unset by default)
- your SSH server has a free slot and the job may go there

A job stays here when: its lane reaches its model through a gateway, its lane needs a key that may not be sent
to a box (`offload_key`), there is no git repo, the brief names files or tools that only exist here, or it has
`where: host`. After two failed boxes it waits for a slot on this machine.

## What never leaves this machine

- **SSH server:** repos whose git folder path or origin URL contains a word in the deny list, and briefs marked
  `privacy: private` or caught by the privacy scan. The default list is
  `broker, wallet, trading, crypto, secrets`. Setting `sandbox.ssh.deny` replaces it, so copy the words you
  want to keep. Folders that are not git repos are not sent.
- **Agent37 and Devin have no repo deny list.** A private repo goes there if the lane is allowed to see it.
  Do not point them at a repo you would not upload. An Agent37 box that held a private repo is not handed
  to a public-only lane again.
- **What a box receives:** SSH and Agent37 get a git bundle with the history of `main` (or `master`) and of
  branches the brief names. Devin gets a snapshot without history. Outside files the brief names are copied
  only if they pass checks for size and secrets.

## Keys

- SSH: your private key stays here. Job environment variables are sent inside the script on SSH input,
  not on a command line.
- A lane without its own `key` setting uses your opencode key file (`site.opencode_key`). It is written
  to `/tmp/oc-key` in the box, read and removed by the job command.
- A lane with a key is sent only if `offload_key` allows it. An Agent37 box that received keys in its
  environment is deleted after the job.
- A result that contains one of the sent keys is rejected.
- Any box that gets a key can read it. Use keys you can revoke.

## Set up each one

Settings live in `~/.config/crss/routing.json`. The example config has no box set up; add the blocks below.

### Your own server (SSH)

The server needs the root helper `/usr/local/sbin/jobctl`. [examples/ssh-server](../examples/ssh-server/README.md)
installs it on a fresh Ubuntu or Debian server.

    {
      "sandbox": {
        "provider": ["ssh"],
        "run_timeout_s": 1800,
        "ssh": {
          "host": "server.example.com",
          "admin": "swarm",
          "port": 22,
          "key": "~/.ssh/swarm_box",
          "slots": 4,
          "lease_s": 7200,
          "deny": ["broker", "wallet", "trading", "crypto", "secrets", "my-private-repo"]
        }
      }
    }

Defaults: `admin` "agents", `port` 22, `key` `~/.ssh/id_ed25519`, `slots` 1, `lease_s` 7200. The box is off
while `host` is empty. Keep `slots` no higher than the server's job users. A lease that outlives `lease_s` is
wiped by the server, so keep it above your longest job. The server's host key is trusted on first use.

`box/jobparity.sh` runs each job type in `box/jobtypes.list` on this host and as a leased job user and compares exit codes and test counts (`--compare HOST BOX` compares saved results offline); it refuses repos matching `sandbox.ssh.deny` or with no readable deny list.

The box needs your agent tool (`opencode`), or it downloads it in each job. `node` and `npm` are needed for
projects that use them. Jobs have no root on the box.

### Agent37

Put the API key alone in `~/secrets/agent37_api.key`, mode 600.

    {
      "sandbox": {"provider": ["agent37"], "run_timeout_s": 1800},
      "agent37": {"pool_max": 4, "max_uses": 5, "max_age_s": 10800, "spend_month_usd": 50}
    }

All `agent37` fields are optional. `spend_month_usd` only sends a warning; it does not stop spending.
When the balance is $0.05 or less, the swarm stops and deletes its boxes. A 429 or 403 answer stops all
calls for a while. The orphan sweep deletes boxes on the account that this process does not own once they are
older than the longest lane time limit plus 10 minutes, so use an account that only the swarm uses.

### Devin cloud

Install and sign in to the `devin` CLI, then:

    {
      "tick": {"devin_stop_pct": 90},
      "sandbox": {"provider": ["devin"], "host_repo": "your-org/your-repo", "run_timeout_s": 1800}
    }

Use it with a brief that has `lane: devin` and `where: sandbox`. The swarm keeps one sandbox and reuses it
while it answers. It cannot delete sandboxes: remove them in Devin yourself. Job environment variables are not
passed to Devin.

### Hamster

Hamster is a model lane, not a box. The brief (and for reviews or edits, the diff or named files) is sent to
the service. Add `~/secrets/tryhamster/instance.json` and `token.json`, set `site.hamster_org` and
`site.hamster_instance`, and add a lane with `"tool": "hamster"`. See [REFERENCE.md](REFERENCE.md) for lane fields.
`swarm hamster --sandbox` is also used for queued build briefs when `lanes.hamster.sandbox` is true and the repo and brief are public (public-only lane rule); reviews keep using the normal ask. It is off by default (`false`) and returns the work as commits on the job branch.

## Reuse, deletion, crashes and restarts

| | After a job | After a restart or crash |
|---|---|---|
| This machine | worktree kept until landed or tidied | unfinished work is saved as a commit and queued again |
| SSH server | the job user is wiped and freed | the job is queued again; a server timer wipes the old user when its lease ends |
| Agent37 | cleaned and kept in a pool; deleted if old, used `max_uses` times, pool full, keys were sent, or the job failed | a long job (over 500 s) keeps running; the swarm reconnects and collects it. Idle boxes are deleted |
| Devin | kept | the job is queued again |

When the service is stopped, unfinished work on this machine and on the SSH server is saved or queued again.

## Tests during landing

Landing tries the test command off this machine first:

1. Your SSH server, when it is reachable and the repo is allowed (swarm's own repo only when
   `sandbox.ssh.test_root` is true).
2. For swarm's own repo, `boxrun` when that command is installed.
3. Agent37, when it is in `sandbox.provider` and available; it is never used for swarm's own repo.

A pass in any box counts. When no box passes, the test runs on this machine, and that result wins. If a
test inside `boxrun` times out or an Agent37 test makes no progress for 20 minutes, the branch counts as
not tested and does not merge. The box gets a copy of your routing config file, so keep secrets out of it.
