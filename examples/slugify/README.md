# Example: one small function, from brief to merge

`slugify.md` is the brief from the main README. This is what each step prints on a clean install.

```console
$ current/swarm add slugify.md
queued slugify (lane any, 251 bytes); queue position 1 of 1, ETA unknown (too few finished jobs)
$ current/swarm wait slugify
01:26Z	local	slugify	ok	commits=1 sha=6727fcb dirty=0 model=provider/model-name	0s	slugify.local.log
```

The runner then queues the review, `rv-slugify`. The wait line has no review verdict. When the review has finished, `swarm status` adds it to the job's row:

```console
$ current/swarm status slugify
01:26Z	local	slugify	ok	commits=1 sha=6727fcb dirty=0 model=provider/model-name	0s	slugify.local.log	rv=land	rv2=none
```

Then the landing pass tests the branch and merges it:

```console
$ current/swarm train
12-27 01:26Z	train	train: 1 branches; project lane/slugify-swarm: merged af512f5 (lane/slugify-train) [briefs spawned 0, briefs folded 0, briefs cached 0]
12-27 01:26Z	restack	rebase: 0 rebased, 0 cached, 0 conflicts, 0 briefs folded, 0 dirty, 0 noop, 0 held
```

In the project:

```console
$ git log --oneline --graph
*   af512f5 Merge lane/slugify-swarm
|\
| * 6727fcb Add slugify
|/
* a2f72af init
```

This run used a script in place of the model, so the job took 0 seconds. A real model takes minutes.
