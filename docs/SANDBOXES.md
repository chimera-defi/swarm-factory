# Where jobs can run

A job runs in a git worktree on this machine unless you set up somewhere else. A worktree keeps file
changes apart, but it is not a sandbox. Boxes give you isolation and take load off your machine.

| Where | What it is | Isolation | You pay for | Turn it on | Limits |
|---|---|---|---|---|---|
| This machine | a worktree per job | none: same user, same files | nothing extra | default | `schedule.host_jobs` jobs (default: half your cores) |
| Local container | a detached container per job on Docker or rootless Podman (`boxes/providers/docker.py`, image from `examples/docker/Dockerfile`) | its own filesystem and PIDs, dropped capabilities, no new privileges; shares the host kernel | nothing extra | `"provider": ["docker"]` and a built `sandbox.docker.image` | `sandbox.docker.slots` (default 2), 512 PIDs, 4 GB memory, 2 CPU |
| Your own server | a throwaway Linux user per job, over SSH (`boxes/providers/ssh.py`) | user, disk, /tmp, network rules; shared kernel | your server | `sandbox.ssh.host` | `slots` (default 1) |
| Agent37 | boxes made on demand (`boxes/providers/agent37.py`) | a separate box; reused between jobs | usage, from a prepaid balance | key file | `pool_max` (default 4), 2 CPU, 4 GB memory, 12 GB disk |
| Devin cloud | a Devin sandbox (`boxes/providers/devin.py`) | a separate machine, reused | your Devin plan | `devin` CLI and `host_repo` | one job at a time, 3 MB upload, no git history |
| Hamster | a hosted model provider with its own delivery sandbox (`boxes/hamster.py`, `adapters/hamster.py`) | the job's tools run in Hamster's delivery sandbox, not on your machine | Hamster balance | a lane with `"tool": "hamster"`; `"sandbox": true` or `swarm hamster --sandbox` for builds | public repos and briefs for sandbox builds; 32,000-byte message cap; `tuning.hamster_max` review diff (26,000 bytes) |
| Your own provider | one Python file in `sandbox.provider_dir` | whatever it provides | whatever it uses | file name in `sandbox.provider` | its own |

## Which box is picked

A brief can ask for a box:

    where: sandbox            # box only; never falls back to this machine
    where: sandbox-or-local   # box first, this machine if the box fails
    run: pytest -q            # the command to run there (needed unless the lane always runs in a sandbox)

`where: host` pins a job to this machine. The pin may be dropped if nothing in the brief needs this machine.

For a `where:` box job, `sandbox.provider` names the providers to try, in order (default `["ssh", "agent37"]`):

- `ssh`: if your server is reachable, the repo is allowed and the brief is not private. It costs nothing per job, so it
  is also tried first when the list names only `agent37`.
- `docker`: a local container, when Docker or rootless Podman is installed; the configured `sandbox.docker.image` must be built.
- `agent37`: if it has a key and balance.
- `devin`: only for briefs of your first lane with `"tool": "devin"`.
- the name of your own provider file, see [Add a provider](#add-a-provider).

A Hamster lane is its own provider and sandbox: its builds run in Hamster's delivery sandbox when
`lanes.<name>.sandbox` is true and the repo and brief are public; reviews and edits use the normal ask path (see [Hamster](#hamster-provider-sandbox)).

A box job gets a second try on a fresh box. Once your command has started, no other provider runs it again.

## When a job moves off this machine by itself

Only lanes that can run on a box move by themselves (an `opencode`-backed lane, or a lane whose CLI the SSH box signs in). The first of these that is true moves the job:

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
  `privacy: private` or caught by the privacy scan. The default list is `["secrets"]`. Setting `sandbox.ssh.deny`
  replaces it. A refused job says `repo denied on box`. Folders that are not git repos are not sent.
- **Agent37 and Devin have no repo deny list.** A private repo goes there if the lane is allowed to see it.
  Do not point them at a repo you would not upload. An Agent37 box that held a private repo is not handed
  to a public-only lane again.
- **Your config file.** A box gets a small one with the lane that runs the job: tool, model, gateway and limits. No
  address, key, path, repo list or other lane is in it.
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

Settings live in `~/.config/swarm/routing.json`. The example config has no box set up; add the blocks below.

### Local container (Docker or rootless Podman)

The container sandbox needs `docker` or `podman` on this machine and an image built from
[examples/docker/Dockerfile](../examples/docker/Dockerfile) (or your own with `git`, the job tools and a
writable workspace user). Build the default image with:

    docker build -t swarm-sandbox:latest -f examples/docker/Dockerfile examples/docker

Then list the provider:

    {
      "sandbox": {
        "provider": ["docker"],
        "docker": {
          "runtime": "auto",
          "image": "swarm-sandbox:latest",
          "slots": 2,
          "pids_limit": 512,
          "memory": "4g",
          "cpus": 2,
          "workspace": "/workspace"
        }
      }
    }

`runtime` is `auto` (docker, else podman), `docker` or `podman`. Each job gets its own container, started
with `--rm`, a PID limit, a memory limit, a CPU limit, dropped capabilities and no new privileges, and it is
force-removed when the job ends, a command times out, or `swarm cancel` stops the job (the container is killed
and removed within seconds, so the cancel ends the job and its row says cancelled). A solo box job's time limit
is the brief's `timeout:` header, else the lane's `time_limit_s` (for a `where: sandbox` command,
`sandbox.run_timeout_s`). Job environment variables reach the runtime only through a temporary 0600 `--env-file` deleted immediately, never
on the command line, and no host folder is mounted into the container. The container shares the host kernel;
it is not a virtual machine. Its network is the runtime's default container network.

Live proof (Docker 29.1.3, 12-31, image built with `docker build -t swarm-sandbox:latest -f examples/docker/Dockerfile examples/docker`): one job through the provider end to end — `open` created `swarm-live-...-<hex>`, `drs` ran commands (marker text `<<<X>>>` returned between the marks, else stdout+stderr), `put`/`get` round-tripped raw bytes and a local file, `delete` removed the container mid-exec (the running command died rc=137, later `drs` said `No such container`), a `timeout` returned `(124, "container command timed out after Ns")` and force-removed the container, and `docker ps -a` was empty afterwards. `docker inspect` on a live box showed the limits took effect: `PidsLimit 512, Memory 4294967296, NanoCpus 2000000000, CapDrop ["ALL"], SecurityOpt no-new-privileges, AutoRemove true`, workdir `/workspace`, user `sandbox`. A secret in the job env reached the runtime through the env-file: `drs(did, "echo SECRET_IS:$JOB_SECRET", env={"JOB_SECRET": "env-file-value-123"})` printed `SECRET_IS:env-file-value-123`; the temp 0600 env-file was deleted before the call returned (hermetic tests pin that no argv ever carries the value).

### Your own server (SSH)

The server needs the root helper `/usr/local/sbin/jobctl`. [examples/ssh-server](../examples/ssh-server/README.md)
installs it on a fresh Ubuntu or Debian server.
Its `setup.sh` needs root on that server.

    {
      "sandbox": {
        "provider": ["ssh"],
        "run_timeout_s": 1800,
        "ssh": {
          "host": "server.example.com",
          "admin": "swarm",
          "port": 22,
          "key": "~/.ssh/example_key",
          "slots": 4,
          "lease_s": 10800,
          "deny": ["secrets", "my-private-repo"]
        }
      }
    }

Defaults: `admin` "swarm", `port` 22, `key` `~/.ssh/id_ed25519`, `slots` 1, `lease_s` 10800. The box is off
while `host` is empty. Keep `slots` no higher than the server's job users. A lease that outlives `lease_s` is
wiped by the server, so keep it above your longest job. The server's host key is trusted on first use.

Scripts for the server, all run from this machine. They read `sandbox.ssh`; to use other values, copy
`scripts/box/box.env.example` to `scripts/box/box.env`.

- `scripts/box/push.sh` installs the tools listed in the file `sandbox.ssh.tools` names. Start from
  `scripts/box/tools.manifest.example`. Versions and checksums you leave as `-` are taken from this machine. The install step
  runs as root, so the admin user needs sudo for it; the user `setup.sh` makes may only run `jobctl`.
- `scripts/box/parity.sh` compares those tool versions here and on the server.
- `scripts/box/jobparity.sh` runs each job type in `scripts/box/jobtypes.list` on this host and as a leased job user and
  compares exit codes and test counts (`--compare HOST BOX` compares saved results offline). It refuses repos matching
  `sandbox.ssh.deny`, and runs nothing when that list is not in your config.
- `scripts/box/mirror_sync.py` keeps a read-only copy of chosen repos and files on the server. It is off until you set
  `sandbox.ssh.mirror` (the directory there, `/srv/swarm-mirror` with `setup.sh`) and `sandbox.ssh.mirror_list` (a file
  with lines `repo PATH` or `file PATH`, relative to your home). It needs `rsync` on both machines and
  [gitleaks](https://github.com/gitleaks/gitleaks) on this one, and sends nothing without gitleaks. `swarm tick` then sends what changed. To give jobs those
  files at the same paths as here, run `samepaths_install.sh` on the server once.

The box needs your agent tool (`opencode`), or it downloads it in each job. `node` and `npm` are needed for
projects that use them. Jobs have no root on the box.

### Agent37

Put the API key alone in the file `site.agent37_key` names (default `~/.config/swarm/secrets/agent37.key`), mode 600.

    {
      "sandbox": {"provider": ["agent37"], "run_timeout_s": 1800},
      "agent37": {"pool_max": 4, "max_uses": 5, "max_age_s": 10800, "spend_month_usd": 50}
    }

All `agent37` fields are optional; [REFERENCE.md](REFERENCE.md) lists them, with `resources` (box size) and
`opencode_version`. `spend_month_usd` only sends a warning; it does not stop spending. Warnings go to the log and to
the command in `site.notify_cmd`. When the balance is `min_balance` ($0.05) or less, the swarm stops and deletes its boxes. A 429 or 403 answer stops all
calls for a while. The orphan sweep deletes boxes on the account that this process does not own once they are
older than the longest lane time limit plus 10 minutes, so use an account that only the swarm uses.

### Devin cloud

Install and sign in to the `devin` CLI, then:

    {
      "tick": {"devin_stop_pct": 90},
      "sandbox": {"provider": ["devin"], "host_repo": "your-org/your-repo", "run_timeout_s": 1800}
    }

Use it with a brief naming the Devin lane (`lane: devin`, unless the host lists it in `brief.ignored_lane_pins`, where the pin runs as `any`) and `where: sandbox`. The swarm keeps one sandbox and reuses it
while it answers. It cannot delete sandboxes: remove them in Devin yourself. Job environment variables are not
passed to Devin.

### Add a provider

A provider is one Python file. Set `sandbox.provider_dir` to a folder, put `mybox.py` in it and list `"mybox"` in
`sandbox.provider`. A file with the name of a shipped provider replaces it.

    import contextlib, subprocess, my_cloud

    PRIVATE = False                        # True: may hold private code

    def available():                       # configured and reachable now
        return my_cloud.signed_in()

    @contextlib.contextmanager
    def open(job):                         # job.lane, job.task, job.tree, job.fresh, job.env
        did = my_cloud.create()
        try: yield did
        finally: my_cloud.delete(did)

    def drs(did, cmd, timeout, env=None):  # run a shell command: (exit code, text)
        ...

    def put(did, path, data): ...          # bytes or a local pathlib.Path; return True
    def get(did, path): ...                # return bytes

`drs` returns what the command printed between `<<<` and `>>>`, or all output when there are no marks. Slots, retries
and the other optional names are described in `src/swarm/boxes/providers/__init__.py`; the shipped providers beside
it are examples. A file that does not load is skipped, and a job that finds no provider names the reason.

### Hamster (provider + sandbox)

Hamster is a hosted model provider **and** a delivery sandbox: `boxes/hamster.py` is the service client and
delivery-sandbox handling, and `adapters/hamster.py` is the model lane, so it can both execute models and
deliver work from its own remote sandbox. Add `instance.json` and `token.json` to the folder
`site.hamster_secrets` names (default `~/.config/swarm/secrets/hamster`), set `site.hamster_org` and
`site.hamster_instance`, and add a lane with `"tool": "hamster"`. See [REFERENCE.md](REFERENCE.md) for lane fields.

On your own SSH job server, the admin copy is `~/secrets/hamster/instance.json` and
`~/secrets/hamster/token.json`, mode 600. `jobctl` copies exactly those two files into a lease when the swarm
asks for the `hamster` login; the host-only refresh helper (`auth.py`) is not copied, and wiping the lease never
writes a changed token back over the admin copy. The box job gets the lane's model and balance floor plus the
organisation and instance ids in its reduced routing file.

- Ask mode (reviews, one-shot prompts): the brief, and for a review the diff (up to `tuning.hamster_max`,
  26,000 bytes), are sent to the service; answers are plain text or edit blocks. This never runs tools on
  your machine.
- Delivery sandbox (builds): `swarm hamster --sandbox` pushes the current branch of a clean, named git
  worktree to a throwaway repository/branch, has Hamster's coding session implement the brief, run the
  relevant tests and push the branch back, then fetches and merges the commits onto the job branch. It is
  used for queued build briefs when `lanes.<name>.sandbox` is `true` (off by default) and the repo and brief
  are public (public-only lane rule); reviews keep using the normal ask. If Our Git is unavailable (status
  501, code `not_configured`) it falls back to edit mode. A matched public GitHub origin uses a throwaway
  `swarm-<key>` branch that is deleted afterwards.

Limits: the provider caps a message at 32,000 bytes, so reviews are limited by `tuning.hamster_max` and
edit mode sends only the named tracked files that fit. The sandbox path needs a clean named branch and a
public repo/brief, returns work as commits on the job branch, and bills the Hamster balance.

## Reuse, deletion, crashes and restarts

| | After a job | After a restart or crash |
|---|---|---|
| This machine | worktree kept until landed or tidied | unfinished work is saved as a commit and queued again |
| Local container | force-removed (`--rm` and `rm -f`) | the job is queued again |
| SSH server | the job user is wiped and freed | the job is queued again; a server timer wipes the old user when its lease ends |
| Agent37 | cleaned and kept in a pool; deleted if old, used `max_uses` times, pool full, keys were sent, or the job failed | a long job (over 500 s) keeps running; the swarm reconnects and collects it. Idle boxes are deleted |
| Devin | kept | the job is queued again |
| Hamster | nothing kept here; its delivery sandbox work returns as commits on the job branch | the job is queued again |

When the service is stopped, unfinished work on this machine and on the SSH server is saved or queued again.

## Tests during landing

Landing tries the test command off this machine first:

1. Your SSH server, when it is reachable and the repo is allowed (swarm's own repo only when
   `sandbox.ssh.test_root` is true).
2. For swarm's own repo, the command in `landing.remote_tests_cmd`, when it is set.
3. Agent37, when it is in `sandbox.provider` and available; it is never used for swarm's own repo.

A pass in any box counts. When no box passes, the test runs on this machine, and that result wins. If a
test in that remote command times out or an Agent37 test makes no progress for 20 minutes, the branch counts as
not tested and does not merge. A test box still gets a copy of your
whole routing config file, so keep secrets out of it.