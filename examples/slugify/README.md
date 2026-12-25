# Example: one small function, from brief to merge

`slugify.md` is the brief from the main README. This is what each step prints on a clean install.

```console
$ current/swarm add slugify.md
queued slugify (lane any, 253 bytes); queue position 1 of 1, ETA unknown (no recent drain)
$ current/swarm wait slugify
01:26Z	local	slugify	ok	commits=1 sha=5a87038 dirty=0 model=provider/model-name	2s	slugify.local.log
```

The runner then queues the review, `rv-slugify`. When it has finished, the job's row carries the verdict:

```console
$ current/swarm status slugify
01:26Z	local	slugify	ok	commits=1 sha=5a87038 dirty=0 model=provider/model-name	2s	slugify.local.log	rv=land	rv2=none
$ current/swarm train
train: 1 branches; project lane/slugify-swarm: merged b10f12e (lane/slugify-train)
```

In the project:

```console
$ git log --oneline --graph
*   b10f12e Merge lane/slugify-swarm
|\
| * 5a87038 Add slugify
|/
* ff86ab6 init
```

This run used a script in place of the model, so the job took 2 seconds. A real model takes minutes.
