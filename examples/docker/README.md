# Run a job in a local container

`Dockerfile` builds the default image for the local container box provider (`sandbox.provider: ["docker"]`).
Each job gets its own container with a PID limit, a memory limit and a CPU limit, and the container is removed
afterwards. The container shares the host kernel; it is not a virtual machine.

Build the image with Docker:

    docker build -t swarm-sandbox:latest -f examples/docker/Dockerfile examples/docker

For rootless Podman, use `podman build` with the same arguments. Then add the provider to your config
(see [docs/SANDBOXES.md](../../docs/SANDBOXES.md)):

    {
      "sandbox": {
        "provider": ["docker"],
        "docker": {"runtime": "auto", "image": "swarm-sandbox:latest"}
      }
    }

`runtime` is `auto` (Docker, else Podman), `docker` or `podman`. The image has Python 3.12, `git` and `uv`.
Add the tool your job command needs, or run a plain command with `run:`. One brief that uses it:

```text
cwd: /absolute/path/to/repo
lane: any
where: sandbox
run: git status
```

Other container settings (`slots`, `pids_limit`, `memory`, `cpus`, `workspace`) are in
[docs/REFERENCE.md](../../docs/REFERENCE.md).
