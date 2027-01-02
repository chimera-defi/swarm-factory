"""Hamster (tryhamster / Chief) MCP client and delivery-sandbox handling. Functions that talk to the service take ``call`` in,"""
from __future__ import annotations

import hashlib, json, os, pathlib, re, subprocess, sys, threading, time

if __package__:
    from swarm.core import config as _config, settings
    from swarm.core.landing import state as _landing_state
    from .base import http
else:
    import urllib.error, urllib.request

    def http(method, url, data=None, headers=None, timeout=60, opener=None):
        """One box HTTP call: (status, body bytes); 4xx/5xx come back as (code, error body) for caller-specific."""
        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        try:
            with (opener or urllib.request.urlopen)(req, timeout=timeout) as r: return r.status, r.read()
        except urllib.error.HTTPError as e: return e.code, e.read()

    def _routing():
        path = os.environ.get("SWARM_ROUTING")
        try: return json.loads(pathlib.Path(path).expanduser().read_text()) if path else {}
        except (OSError, ValueError): return {}

    class _Config:
        """The small part of swarm.core.config this one-file box runtime reads."""
        DEFAULTS = {"hamster_secrets": "~/.config/swarm/secrets/hamster", "hamster_instance": "", "hamster_org": ""}

        @staticmethod
        def site(key):
            site = _routing().get("site")
            return site.get(key, _Config.DEFAULTS.get(key, "")) if isinstance(site, dict) else _Config.DEFAULTS.get(key, "")

        @staticmethod
        def site_path(key):
            value = _Config.site(key)
            return pathlib.Path(os.path.expanduser(value)) if value else None

        @staticmethod
        def unowned():
            repos = _routing().get("repos")
            return set((repos or {}).get("unowned") or []) if isinstance(repos, dict) else set()

        @staticmethod
        def _block(name):
            block = _routing().get(name)
            return block if isinstance(block, dict) else {}

    class _Settings:
        @staticmethod
        def lane(row, key):
            return (row or {}).get(key, 0.0 if key == "floor_usd" else None) if isinstance(row or {}, dict) else None

    class _LandingState:
        @staticmethod
        def run_git(cwd, *args, timeout=None, **_kw):
            try: return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.SubprocessError): return None

    _config, settings, _landing_state = _Config, _Settings, _LandingState

SEC = _config.site_path("hamster_secrets")
URL, ACCOUNT = "https://workbench.tryhamster.com/mcp", "https://tryhamster.com/mcp"
INSTANCE = _config.site("hamster_instance")   # Micro: Chief is hosted, the instance size does not limit a job
COLD_S = 360   # an ask with no step done after this long is stuck on a cold workspace
ORG = _config.site("hamster_org")
GIT_TIMEOUT = 300


def call(tool, args, url=URL, key="instance.json"):
    """One MCP tool call, returned as parsed JSON. HTTP errors (401 expired token, 429) raise; no retry."""
    try: token = json.loads((SEC / key).read_text())["access_token"]
    except OSError: raise SystemExit(f"hamster: no login file {SEC / key}; see docs/SANDBOXES.md") from None
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    status, raw = http("POST", url, json.dumps(body).encode(), {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}", "User-Agent": "generic-client/1"}, 120)
    if status >= 400: raise SystemExit(f"hamster: HTTP {status} on {tool}: {raw.decode(errors='replace')[:300]}")
    out = json.loads(raw)
    res = out.get("result") or {}
    text = "".join(c.get("text", "") for c in res.get("content", []))
    if "error" in out or res.get("isError"): raise SystemExit(f"hamster: {tool} failed: {(out.get('error') or text)}"[:600])
    try: return json.JSONDecoder().raw_decode(text)[0]   # JSON, sometimes followed by prose
    except ValueError: return {"text": text}


def balance(call):
    return float(call("get_billing", {"organizationId": ORG}, ACCOUNT, "token.json")["available"])


MESSAGE_MAX = 32000   # provider limit: "Enter a message of at most 32,000 bytes"
MAX_FILES, MAX_BRIEF = 24000, 6000   # bytes: a "small" build or fix brief, and the files it names (prompt stays under MESSAGE_MAX)
REPO_PATH = "source/our-git/repositories?key=swarm-{key}"
DISCOVERY_PATH = "discovery?key=swarm-{key}"
SOURCE_READ = "source"
THREAD_READ = "threads/{tid}"
SANDBOX_NOTE = """Chief, start exactly one delivery thread for the repository and branch below and begin delivery now.
Repository: {repo} ({url})
Branch: {branch}
Base commit: {base}
Have the coding session check out {branch} in its delivery sandbox, implement the brief, run the relevant tests, commit and push branch {branch} back to this repository.
"""
URL_KEYS = ("pushurl", "push_url", "remote", "remoteurl", "cloneurl", "clone_url", "repositoryurl", "repo_url", "url", "html_url")
BRANCH_KEYS = ("branch", "headref", "head_ref", "branch_name", "branchname")
STATE_KEYS = ("status", "state")
THREAD_KEYS = ("threadid", "thread_id", "id")
EDIT = """You have no repo access and cannot run anything: the files the brief names follow in full. Make the change it asks for (someone else tests and commits it).
Reply with edit blocks only, one per change, in exactly this form:
@@FILE path
@@FIND
exact existing lines, enough to be unique
@@WITH
replacement lines
@@END
For a new file leave the FIND part empty. After the last block write DONE on its own line. If nothing should change, write NOCHANGE and the reason."""
BLOCK = re.compile(r"^@@FILE (.+?)\n@@FIND\n(.*?)^@@WITH\n(.*?)^@@END[ \t]*$", re.S | re.M)


def git(cwd, *args):
    r = _git(cwd, *args)
    return r.stdout if r.returncode == 0 else ""


def files(brief, cwd):
    """Tracked files the brief names (path, or a unique file name), if together they fit the prompt. [] = n."""
    if len(brief.encode()) > MAX_BRIEF: return []
    tracked = git(cwd, "ls-files").splitlines()
    found = []
    for word in re.findall(r"[\w./-]+\.\w+", brief):
        word = word.removeprefix(f"{cwd}/").removeprefix("./")
        hit = [word] if word in tracked else [t for t in tracked if t.endswith("/" + word)]
        if len(hit) == 1 and hit[0] not in found: found.append(hit[0])
    budget = min(MAX_FILES, MESSAGE_MAX - len(EDIT.encode()) - len(brief.encode()) - 400)   # room for ask()'s suffix
    if budget <= 0: return []
    try: total = sum(len(f"\n\n===== {f} =====\n".encode()) + len((pathlib.Path(cwd) / f).read_text().encode()) for f in found)
    except (OSError, UnicodeDecodeError): return []
    return found if total <= budget else []


def apply(answer, cwd, allowed, subject):
    """Write and commit the edit blocks; all of them or none. Returns (exit code, note)."""
    blocks = BLOCK.findall(answer)
    if not blocks: return (0, "no change") if "NOCHANGE" in answer else (1, "no edit blocks in the answer")
    root, new = pathlib.Path(cwd).resolve(), {}
    for name, find, put in blocks:
        name = name.strip()
        path = (root / name).resolve()
        if not path.is_relative_to(root) or ".git" in path.parts or (path.exists() and name not in allowed): return 1, f"edit outside the named files: {name}"
        text = new.get(path, path.read_text() if path.exists() else "")
        if not find:
            if text: return 1, f"empty FIND on an existing file: {name}"
            new[path] = put
        elif text.count(find) == 1: new[path] = text.replace(find, put)
        else: return 1, f"FIND matched {text.count(find)} times in {name}"
    for path, text in new.items():
        try:
            if path.suffix == ".py": compile(text, str(path), "exec")
            if path.suffix == ".sh" and subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True).returncode: raise SyntaxError("bash -n failed")
        except SyntaxError as e: return 1, f"syntax error in {path.name}: {e}"
    for path, text in new.items():
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text)
    names = [str(p.relative_to(root)) for p in new]
    git(cwd, "add", "--", *names)
    if _git(cwd, "commit", "-qm", f"hamster: {subject[:60]}").returncode:
        return (0, "no change") if not git(cwd, "status", "--porcelain") else (1, "git commit failed")
    return 0, "committed " + ", ".join(names)


def _retryable_read_503(e):
    s = str(e)
    return bool(re.search(r"hamster: HTTP 503 on read\b", s) or (re.search(r'"status"\s*:\s*503\b', s) and re.search(r'"retryable"\s*:\s*true\b', s)))


def _read(call, path, tries=3):
    """call('read') with up to 3 retries on a retryable 503, sleeping 10-20 s between attempts."""
    for attempt in range(tries + 1):
        try: return call("read", {"path": path})
        except SystemExit as e:
            if attempt >= tries or not _retryable_read_503(e): raise
            time.sleep(min(20, 10 + 5 * attempt))


def _record_calls(usage, response):
    """Use explicit provider metadata from any result/usage level, never tool names in the answer text."""
    if usage is None or response is None: return
    todo = [response]
    while todo:
        obj = todo.pop()
        if isinstance(obj, list): todo.extend(obj); continue
        if not isinstance(obj, dict): continue
        todo.extend(v for k, v in obj.items() if k != "usage")
        if isinstance(obj.get("usage"), (dict, list)): todo.append(obj["usage"])
        for key, field in (("input_tokens", "tokens_in"), ("prompt_tokens", "tokens_in"), ("tokens_in", "tokens_in"),
                           ("output_tokens", "tokens_out"), ("completion_tokens", "tokens_out"), ("tokens_out", "tokens_out")):
            value = obj.get(key)
            if type(value) is int and value >= 0:
                usage.setdefault(field, value)
        for key in ("tool_calls", "toolCalls", "toolCallCount", "tool_call_count"):
            value = obj.get(key)
            if isinstance(value, list): value = len(value)
            if type(value) is int and value >= 0:
                usage["tool_calls"] = value
                break


def ask(call, brief, limit=1140, pause=10, edit=False, usage=None):
    """(exit code, answer). A retry of the same brief reuses its key, so it is charged once."""
    brief += "\n\nDo not publish anything or start threads." if edit else "\n\nAnswer in plain text, without backticks or markdown links (such an answer has arrived cut off). Do not publish anything or start threads."
    if len(brief.encode()) > MESSAGE_MAX: raise SystemExit(f"hamster: message {len(brief.encode())} bytes is over the {MESSAGE_MAX}-byte limit")
    path = "discovery?key=swarm-" + hashlib.sha256(brief.encode()).hexdigest()[:32]
    try: d = call("create", {"path": path, "body": brief})
    except SystemExit as e:   # first ask after a quiet spell: Chief's workspace is starting; the same key applies once
        if not any(s in str(e) for s in ('"unavailable"', "'unavailable'", "model_call_unavailable")): raise
        time.sleep(30); d = call("create", {"path": path, "body": brief})
    iid, end, t0, resent, recovered = d.get("invocationId"), time.time() + limit, time.time(), 0, False
    msg = lambda suffix, body: call("message", {"path": f"discovery/{iid}?key={path[-32:]}-{suffix}", "body": body})
    while iid and time.time() < end:
        state, err = d.get("status"), d.get("error") or {}
        failure = (err.get("failure") or {}) if isinstance(err, dict) else {}
        if state == "failed" and failure.get("code") == "model_call_unavailable" and failure.get("retryable") is True and not recovered and end - time.time() > 15:
            recovered = True; time.sleep(15)
            if time.time() >= end: break
            d = msg("model1", "Continue the original request and give the full answer.")
        elif state == "failed" and failure.get("code") == "model_reply_empty" and resent < 3:
            resent += 1; d = msg(f"empty{resent}", "Your last reply was empty. Continue and give the full answer.")
        elif state == "working":
            time.sleep(min(pause, max(0, end - time.time())))
            d = _read(call, f"discovery/{iid}")
            prog = d.get("progress")
            stalled = prog.get("stalled") if isinstance(prog, dict) else None
            if time.time() - t0 > COLD_S and stalled: break
        else: break
    state = d.get("status")
    _record_calls(usage, d)
    if state == "completed":
        answer = text_of(d)
        if edit and iid and "NOCHANGE" not in answer and not re.search(r"^DONE\s*$", answer, re.M):   # cut off; one follow-up recovers
            d = msg("again", "Your answer arrived cut off. Send every edit block again, then DONE.")
            while d.get("status") == "working" and time.time() < end:
                time.sleep(pause); d = _read(call, f"discovery/{iid}")
            answer = text_of(d)
            _record_calls(usage, d)
        return 0, answer
    if state in ("working", "input_required") and iid:   # nobody answers a swarm question: stop the ask so it stops spending
        call("update", {"path": f"discovery/{iid}/cancellation"})
    return (124 if state == "working" else 1), f"hamster: ask {iid} ended {state}: {json.dumps(d.get('error') or d.get('inputRequests') or d)[:800]}"


def text_of(d):
    res = d.get("result")
    return (res.get("text") if isinstance(res, dict) else res) or ""


def field(obj, keys):
    """First non-empty string value for the most preferred key, depth-first through dicts/lists."""
    if isinstance(obj, dict):
        for want in keys:
            for k, v in obj.items():
                if k.lower() == want and isinstance(v, str) and v.strip(): return v.strip()
        vals = obj.values()
    elif isinstance(obj, list): vals = obj
    else: return None
    return next((r for v in vals if (r := field(v, keys))), None)


def _git(cwd, *args):
    """Return status 124 and a diagnostic when the sandbox git command cannot run."""
    r = _landing_state.run_git(cwd, *args, timeout=GIT_TIMEOUT)
    return r if r is not None else subprocess.CompletedProcess(["git", "-C", str(cwd), *args], 124, "", "git timed out")


def git_run(cwd, *args, check=True):
    r = _git(cwd, *args)
    if check and r.returncode: raise SystemExit(f"hamster: git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


def clone_of(call, d, name):
    """Clone URL of the created Our Git repo: from the create result, else matched in read source."""
    repo = d.get("repository") if isinstance(d, dict) else None
    if isinstance(repo, dict):
        if u := field(repo, URL_KEYS): return u, repo.get("fullName") or name
    src = call("read", {"path": SOURCE_READ})
    for r in (src.get("repositories") or []) if isinstance(src, dict) else []:
        fn = str(r.get("fullName") or "") if isinstance(r, dict) else ""
        if fn == name or fn.endswith("/" + name) or (d.get("repositoryId") and r.get("repositoryId") == d.get("repositoryId")):
            if u := field(r, URL_KEYS): return u, r.get("fullName") or name
    raise SystemExit(f"hamster: created repository {name} not found in read source")


def _github_origin(cwd):
    """(owner/name, url) for a github.com origin in https or ssh form, else (None, None)."""
    url = git_run(cwd, "config", "--get", "remote.origin.url", check=False)
    m = re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://(?:[^@/]+@)?github\.com/|git@github\.com:)([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url, re.I)
    return (f"{m.group(1)}/{m.group(2)}", url) if m else (None, None)


def _repo_public(full_name):
    """True only when gh reports the repository PUBLIC; a failed or missing gh is not public."""
    try:
        r = subprocess.run(["gh", "repo", "view", full_name, "--json", "visibility"], capture_output=True, text=True, timeout=30)
        return r.returncode == 0 and (json.loads(r.stdout or "{}").get("visibility") or "").upper() == "PUBLIC"
    except (OSError, subprocess.SubprocessError, ValueError): return False


_SOURCES = {"at": 0.0, "repos": []}   # the one list of connected repositories, for every brief
_ORIGINS = {}                           # folder -> (read at, GitHub name, origin address, folder name)
CONNECTED_TTL = 600
_refreshing = threading.Lock()


def refresh_sources():
    """Read the list of connected repositories once; while Hamster does not answer it is empty until the next read."""
    try:
        src = _read(call, SOURCE_READ, tries=0)
        repos = [r for r in (src.get("repositories") or []) if isinstance(r, dict)] if isinstance(src, dict) else []
    except (Exception, SystemExit): repos = []
    _SOURCES.update(at=time.time(), repos=repos)


def _sources():
    """The last list read. An old one is read again on its own thread: the caller holds the lock every lane needs to start a job."""
    if time.time() - _SOURCES["at"] >= CONNECTED_TTL and _refreshing.acquire(blocking=False):
        def work():
            try: refresh_sources()
            finally: _refreshing.release()
        threading.Thread(target=work, daemon=True).start()
    return _SOURCES["repos"]


def _origin_of(cwd):
    """(GitHub name, origin address, folder name) of cwd's repository, read again after CONNECTED_TTL."""
    key, now = os.path.realpath(cwd), time.time()
    if (hit := _ORIGINS.get(key)) and now - hit[0] < CONNECTED_TTL: return hit[1:]
    top, slug, origin = cwd, None, ""
    try:
        top = git_run(cwd, "rev-parse", "--show-toplevel", check=False) or cwd
        slug, origin = _github_origin(cwd)
        origin = (origin or git_run(cwd, "config", "--get", "remote.origin.url", check=False) or "").rstrip("/")
    except (Exception, SystemExit): pass
    _ORIGINS[key] = (now, slug, origin, os.path.basename(os.path.realpath(top)).removesuffix(".git").casefold())
    return _ORIGINS[key][1:]


def connected(cwd):
    """(fullName, url) of cwd's repository when it is in Hamster's connected source repos and owned, else None."""
    repos = _sources()
    if not repos: return None
    slug, origin, base = _origin_of(cwd)
    unowned = {str(x).casefold() for x in _config.unowned()}
    for r in repos:
        full = str(r.get("fullName") or "")
        short = full.split("/")[-1].casefold() if full else ""
        urls = [str(r.get(k) or "").rstrip("/") for k in URL_KEYS if r.get(k)]
        if slug or origin: matched = (slug and full.casefold() == slug.casefold()) or (origin and origin in urls)
        else: matched = short and short == base
        if matched and not {full.casefold(), short, base} & unowned:
            return (full, next((str(r.get(k)) for k in URL_KEYS if r.get(k)), ""))
    return None


def _github_match(call, cwd):
    """Connected public owned GitHub repo for this worktree's origin, else None."""
    slug, url = _github_origin(cwd)
    if not slug: return None
    try: src = _read(call, SOURCE_READ)
    except SystemExit: return None
    if not isinstance(src, dict) or src.get("githubConnected") is not True: return None
    full = next((r.get("fullName") for r in (src.get("repositories") or [])
                 if isinstance(r, dict) and str(r.get("fullName") or "").casefold() == slug.casefold()), None)
    if not full: return None
    unowned = {str(x).casefold() for x in _config.unowned()}
    if full.casefold() in unowned or full.split("/")[-1].casefold() in unowned: return None
    return (full, url) if _repo_public(full) else None


def _fresh_branch(cwd, url, k):
    for n in range(1, 9):
        b = f"swarm-{k}" + ("" if n == 1 else f"-{n}")
        if b in ("main", "master"): continue
        r = _git(cwd, "ls-remote", "--heads", url, b)
        if r.returncode: raise SystemExit("hamster: could not list branches on GitHub origin")
        if not r.stdout.strip(): return b
    raise SystemExit("hamster: could not find a fresh throwaway branch name")


def _edit_fallback(call, brief, cwd, limit, usage):
    names = files(brief, cwd)
    prompt = EDIT + "\n\nBRIEF:\n" + brief + "".join(f"\n\n===== {n} =====\n{(pathlib.Path(cwd) / n).read_text()}" for n in names)
    rc, text = ask(call, prompt, limit=limit, edit=True, usage=usage)
    if rc == 0:
        rc, note = apply(text, cwd, names, brief.strip().splitlines()[0] if brief.strip() else "")
        text = (text + f"\nhamster: {note}").strip()
    return rc, text


def _deliver(call, brief, cwd, url, repo_name, branch, base, k, limit, pause, usage, t0, push_note=""):
    setup_s, agent0, end = time.time() - t0, time.time(), time.time() + limit
    public_url = f"https://github.com/{repo_name}.git" if push_note else url
    # frame_context names the host checkout and branch, which can differ from both delivery targets.
    frame = re.search(r"(?m)^You are in a fresh git worktree of (/.+?) on branch \S+; work and commit here\. Do not merge or push unless the brief says so\.", brief)
    roots = {os.path.abspath(cwd)}
    if frame:
        roots.add(frame[1])
        brief = brief[:frame.start()] + brief[frame.end():]
    for root in sorted(roots, key=len, reverse=True):
        brief = re.sub(re.escape(root) + r"(?![\w.-])", ".", brief)
    prompt = SANDBOX_NOTE.format(repo=repo_name, url=public_url, branch=branch, base=base) + push_note + "BRIEF:\n" + brief
    try:
        d = call("create", {"path": DISCOVERY_PATH.format(key=k + "d"), "body": prompt}); iid = d.get("invocationId")
        tid = field(d.get("startedThreads") or [], THREAD_KEYS)
        while iid and time.time() < end and d.get("status") == "working":
            time.sleep(min(pause, max(0, end - time.time()))); d = _read(call, f"discovery/{iid}")
            tid = tid or field(d.get("startedThreads") or [], THREAD_KEYS)
    except SystemExit as e: return 1, str(e)
    state = d.get("status")
    _record_calls(usage, d)
    if state in ("working", "input_required") and iid:
        try: call("update", {"path": f"discovery/{iid}/cancellation"})
        except SystemExit: pass
    if state != "completed": return (124 if state == "working" else 1), f"hamster: sandbox ask {iid} ended {state}: {json.dumps(d.get('error') or d.get('inputRequests') or d)[:800]}"
    if not tid: return 1, f"hamster: sandbox ask started no thread: {json.dumps(d)[:400]}"
    th = {"threadId": tid}
    while time.time() < end:
        if (state := th.get("status") or th.get("state") or field(th, STATE_KEYS)) in ("completed", "done", "succeeded", "failed", "error", "closed", "cancelled") or state not in (None, "working", "queued", "running", "pending", "starting"): break
        time.sleep(min(pause, max(0, end - time.time())))
        try: th = _read(call, THREAD_READ.format(tid=tid))
        except SystemExit as e: return 1, str(e)
    state = th.get("status") or th.get("state") or field(th, STATE_KEYS)
    _record_calls(usage, th)
    if state not in ("completed", "done", "succeeded"):
        if state not in ("failed", "error", "closed", "cancelled"):
            try: call("update", {"path": f"threads/{tid}/cancellation"})
            except SystemExit: pass
        return (124 if time.time() >= end else 1), f"hamster: sandbox delivery ended {state}: {json.dumps(th)[:800]}"
    agent_s = time.time() - agent0
    out_branch = next((b.strip() for obj in (th.get("sourceChange"), *(x for x in (*(th.get("sourceChanges") or ()), *(th.get("deliveries") or ())) if isinstance(x, dict)), th)
                       if isinstance(obj, dict) and (b := obj.get("branch") or field(obj, BRANCH_KEYS))), None)
    if push_note: out_branch = branch
    ref = f"refs/hamster/{k}"
    for out_branch in dict.fromkeys((out_branch or branch, branch)):
        fetched = _git(cwd, "fetch", url, f"refs/heads/{out_branch}:{ref}")
        if not fetched.returncode: break
    if fetched.returncode and push_note: return 1, f"hamster: failed to fetch {branch} from GitHub origin"
    if fetched.returncode: return 1, f"hamster: sandbox fetch failed: {(fetched.stderr or fetched.stdout).strip()[:400]}"
    head = git_run(cwd, "rev-parse", ref)
    if head == base: return 1, "hamster: sandbox delivery completed with no new commits"
    if _git(cwd, "merge-base", "--is-ancestor", base, ref).returncode == 0: git_run(cwd, "merge", "--ff-only", ref)
    else:
        cp = _git(cwd, "cherry-pick", f"{base}..{ref}")
        if cp.returncode:
            _git(cwd, "cherry-pick", "--abort")
            return 1, f"hamster: sandbox branch did not fast-forward and cherry-pick failed: {(cp.stderr or cp.stdout).strip()[:400]}"
    answer = text_of(th) or text_of(d) or ""
    note = f"hamster: sandbox merged {out_branch} @ {git_run(cwd, 'rev-parse', '--short', 'HEAD')} setup={setup_s:.0f}s agent={agent_s:.0f}s"
    return 0, (answer + "\n" + note).strip()


def _our_git_unavailable(message):
    prefix = "hamster: create failed: "
    if not message.startswith(prefix):
        return message.startswith("hamster: HTTP 501 on create: ") and "not_configured" in message
    try:
        body = json.loads(message[len(prefix):])
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("code") == "not_configured" and error.get("status") == 501


def sandbox(call, brief, limit=1140, pause=10, cwd=None, usage=None):
    """Push the current branch to a throwaway repo/branch, run Chief's delivery sandbox on it and fetch the result."""
    cwd = cwd or os.getcwd()
    if git_run(cwd, "rev-parse", "--is-inside-work-tree", check=False) != "true": return 1, f"hamster: --sandbox needs a git worktree: {cwd}"
    if git_run(cwd, "status", "--porcelain", check=False): return 1, "hamster: --sandbox needs a clean worktree (commit first)"
    branch = git_run(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if branch in ("HEAD", ""): return 1, "hamster: --sandbox needs a named branch (not detached HEAD)"
    base, t0 = git_run(cwd, "rev-parse", "HEAD"), time.time()
    k = hashlib.sha256((brief + base).encode()).hexdigest()[:24]; name = f"swarm-{k[:16]}"
    gh = _github_match(call, cwd)
    if gh:
        repo_name, url = gh
        try: throwaway = _fresh_branch(cwd, url, k)
        except SystemExit as e: return 1, str(e)
        ref = f"refs/heads/{throwaway}"
        # An empty lease rejects an existing ref. An identical tip can still
        # report success, so require porcelain confirmation of a new branch.
        push = _git(cwd, "push", "--porcelain", f"--force-with-lease={ref}:", url, f"{base}:{ref}")
        if push.returncode or not any(line.startswith("*\t") and line.split("\t")[1].endswith(":" + ref)
                                     for line in push.stdout.splitlines()):
            return 1, f"hamster: failed to create fresh GitHub branch {throwaway}"
        try:
            rc, text = _deliver(call, brief, cwd, url, repo_name, throwaway, base, k, limit, pause, usage, t0,
                                f"Push only branch {throwaway}; do not push any other branch and do not open a pull request.\n")
        finally:
            cleanup = _git(cwd, "push", url, "--delete", throwaway)
        if cleanup.returncode: return rc or 1, text + f"\nhamster: failed to delete GitHub branch {throwaway}"
        return rc, text
    try: d = call("create", {"path": REPO_PATH.format(key=k), "body": name}); url, repo_name = clone_of(call, d, name)
    except SystemExit as e:
        if _our_git_unavailable(str(e)):
            print("hamster: Our Git unavailable (501 not_configured); falling back to --edit")
            return _edit_fallback(call, brief, cwd, limit, usage)
        return 1, str(e)
    push = _git(cwd, "push", url, f"{branch}:refs/heads/{branch}")
    if push.returncode: return 1, f"hamster: sandbox push failed: {(push.stderr or push.stdout).strip()[:400]}"
    return _deliver(call, brief, cwd, url, repo_name, branch, base, k, limit, pause, usage, t0)

def main(argv):
    """`swarm hamster [--limit S] [--edit | --sandbox] BRIEF`: the runner's hamster lane, also usable by hand."""
    limit, edit, use_sandbox = 1140, False, False
    if argv[:1] == ["--limit"]: limit, argv = int(argv[1]), argv[2:]
    if argv[:1] == ["--edit"]: edit, argv = True, argv[1:]
    if argv[:1] == ["--sandbox"]: use_sandbox, argv = True, argv[1:]
    lane = next((L for L in (_config._block("lanes")).values() if L.get("tool") == "hamster"), {}); model = lane.get("model") or "hamster"
    before, floor = balance(call), settings.lane(lane, "floor_usd")
    if before <= floor:   # the instance bills while it sits idle: stop it too (resume_instance brings it back)
        try: call("suspend_instance", {"instanceId": INSTANCE}, ACCOUNT, "token.json")
        except SystemExit as e: print(e)
        raise SystemExit(f"hamster: refused: balance is empty (${before:.2f} <= ${floor} floor)")
    t0 = time.time(); prompt = argv[0]
    if edit and use_sandbox: raise SystemExit("hamster: use either --edit or --sandbox, not both")
    usage = {}
    if use_sandbox:
        rc, text = sandbox(call, prompt, limit=limit, usage=usage)
    else:
        if edit:
            cwd = os.getcwd(); names = files(prompt, cwd)
            prompt = EDIT + "\n\nBRIEF:\n" + prompt + "".join(f"\n\n===== {n} =====\n{(pathlib.Path(cwd) / n).read_text()}" for n in names)
        rc, text = ask(call, prompt, limit=limit, edit=edit, usage=usage)
    print(text)
    if edit and rc == 0:
        rc, note = apply(text, cwd, names, argv[0].strip().splitlines()[0])
        print(f"hamster: {note}")
    after = balance(call)
    suffix = f" tool_calls={usage['tool_calls']}" if "tool_calls" in usage else ""
    brief = argv[0]
    tin_m, tout_m = usage.get("tokens_in"), usage.get("tokens_out")
    if tin_m is not None or tout_m is not None:
        if tin_m is None: tokens = f" tokens=out={tout_m}"
        elif tout_m is None: tokens = f" tokens=in={tin_m}"
        else: tokens = f" tokens=in={tin_m} out={tout_m}"
    else:
        est = round((len(brief.encode()) + len(text.encode())) / 4) if text and not text.startswith("hamster:") else None
        tokens = f" tokens~est={est}" if est else ""
    print(f"hamster: wall={time.time() - t0:.0f}s spent=${before - after:.4f} balance=${after:.4f} model={model}{suffix}{tokens} prompt_bytes={len(prompt.encode())} answer_bytes={len(text.encode())}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
