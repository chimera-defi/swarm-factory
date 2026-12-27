"""What a branch must not bring to main in the repos of landing.scan_repos: an address, a login, a key, or a value of this installation's own config.
A finding names its kind and file:line, never the value. The looks come from core/privacy; without a readable config only those are checked."""
import fnmatch, hashlib, os, re

from swarm.core import config, privacy, settings
from swarm.core.landing import state as landing_state

_VALUES = None   # (cfg) -> {private value: kind}: a fuller list than config_values, handed in by swarm.app with
_WHOLE = lambda value, kind: (r"(?<!\d)" if re.fullmatch(r"[\d.,\s-]+", value) else r"(?<![\w-])") + re.escape(value) + r"(?![\w-])"   # the pattern that finds one
_PLAIN = re.compile(r"(?<![\d.])(?:192\.0\.2|198\.51\.100|203\.0\.113)\.\d{1,3}(?![\d.])|(?<=@)(?:[\w-]+\.)*example\.\w+|\bgit@[\w.-]+")   # reserved for examples; a git host's shared login
_KEY_BODY = re.compile(r"PRIVATE KEY-----\W*(?:\\n)?\W*[A-Za-z0-9+/=]{16}")
_SITE_WORDS = ("supply_words", "usual_places")   # lists of ordinary words
_FIXTURES = frozenset({   # sha256 of the known test-fixture key/token values
    "6ca4c6f396f59833f696aee8d3ebc232cc4e3ee3e8a40ef8410332ba32b2d514",
    "471c70449864bb7e732371d0ad317e606004dabdc686ba83fad587f13bca646f",
    "7da09dff350a6dc6afc33004f439bc6b1cb21030be3fa97c5a6c25f0ed367329",
    "25f94a2a5c7fbaf499c665bc73d67c1c87e496da8985131633ee0a95819db2e8",
    "9480f5dd7dc6cdf6038b58cf35890e11acaddd1323ec2b1de95bb78ae0cce09f",
})


def scanned(repo, repos):
    """True when landing.scan_repos names repo, by folder name or path."""
    real = os.path.realpath(repo)
    return any(str(x) == os.path.basename(real) or os.path.realpath(os.path.expanduser(str(x))) == real for x in repos)


def _texts(node):
    """Every string under node, the names of its objects included."""
    if isinstance(node, dict): return [t for k, v in node.items() for t in (str(k), *_texts(v))]
    if isinstance(node, list): return [t for v in node for t in _texts(v)]
    return [node.strip()] if isinstance(node, str) else []


def _machine_values(cfg):
    """{value: kind} of the configured server, the home folder of its login, and its key."""
    out, site, ssh = {}, cfg.get("site") or {}, (cfg.get("sandbox") or {}).get("ssh") or {}
    for target in (ssh.get("host"), site.get("box_host")):
        user, _, host = str(target or "").rpartition("@")
        if len(host) >= 4 and host != "localhost": out[host] = "server address"
        if user and user not in ("root", "ubuntu"): out[f"/home/{user}"] = "private config value"   # the bare login is often an ordinary word
    for key in (ssh.get("key"), site.get("box_key")):
        name = os.path.basename(str(key or ""))
        if name and name not in privacy._PLAIN_KEYS: out[name] = "key file name"
    return out


def config_values(cfg):
    """{value: kind} of the private repos and the names and paths of the config's site block."""
    repos = cfg.get("repos") or {}
    neutral = {*_texts(config.SITE_NEUTRAL), *(str(v) for v in (cfg.get("export") or {}).get("public") or []), *(os.path.basename(str(v).rstrip("/")) for v in repos.get("public") or [])}
    out = {v: "private repository name" for v in privacy.private_repo_names(cfg) if len(v) >= 4}
    for block, node in (cfg.get("site") or {}).items():
        if block in (*_SITE_WORDS, "box_host", "box_key"): continue
        for text in _texts(node):
            if text.startswith("~/") and text.count("/") > 1: out.setdefault(os.path.expanduser(text), "private config value")
            elif text.startswith("~/") or not re.search(r"\w[-_./@]\w|\d", text) and block != "owners": continue
            if len(text) >= 5: out.setdefault(text, "private config value")
    return {v: kind for v, kind in out.items() if v not in neutral}


def _own_values(cfg):
    """(pattern, {lower-case value: kind}) of the config's values; (None, {}) when they cannot be read."""
    try: values = {v.lower(): kind for v, kind in {**(_VALUES or config_values)(cfg), **_machine_values(cfg)}.items()}
    except Exception as e:
        print(f"leaks: the private config could not be read ({type(e).__name__}): its values are not checked", flush=True)
        return None, {}
    return (re.compile("|".join(_WHOLE(v, values[v]) for v in sorted(values, key=len, reverse=True))) if values else None), values


def _made_up(name, text):
    """True when a literal key/token match is exactly one of the known test-fixture values, matched by hash."""
    if name == "key-assign" and (m := re.search(r"[A-Za-z0-9_\-+/=]{12,}$", text)): text = m[0]
    return hashlib.sha256(text.encode()).hexdigest() in _FIXTURES


def _unsafe(line):
    return any(not _made_up(name, m[0]) for name, rx in privacy.PRIVACY_MARKERS if name in privacy.PRIVACY_UNSAFE for m in rx.finditer(line))


def _look(line, after=""):
    """The kind of private thing a line shows by its look, or ''."""
    if _KEY_BODY.search(line + after): return "private key"
    if _unsafe(line): return "api key / token"
    line = _PLAIN.sub("HOST", line)
    if not privacy.host_literals(line): return ""
    return "login" if privacy._LOGIN.search(line) else "key file name" if any(k not in privacy._PLAIN_KEYS for k in privacy._KEY_FILE.findall(line)) else "server address"


def _diff_lines(repo, *refs, timeout=120):
    rc, out = landing_state.git_output(repo, "diff", "--text", "-U0", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", *refs,
                                       timeout=timeout, text=False, config=("core.quotePath=false",), strip=False)
    path, n, left = "", 0, 0
    for line in out.split("\n") if rc == 0 else ():
        if left and line.startswith(("+", "-")):
            if line[0] == "+": yield path, n, line[1:].replace("\0", ""); n += 1   # UTF-16 text reads as plain
            left -= 1
        elif m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line):
            n, left = int(m[2]), int(m[1] or 1) + int(m[3] or 1)
        elif line.startswith("diff --git "): path = line[len(line) // 2 + 8:].strip('"')   # "a/NAME b/NAME", the same name twice
        elif line.startswith("new file mode"): yield path, 0, path


def added_lines(repo, base, ref):
    """(path, line number, text) of every line ref adds to base, and (path, 0, path) of every file it adds."""
    return _diff_lines(repo, base, ref)


def worktree_lines(repo, base, timeout=120):
    """(path, line number, text) of every line the working tree (committed to HEAD, staged, unstaged) adds to base."""
    return _diff_lines(repo, base, timeout=timeout)


def found_in_lines(lines, cfg=None, private_files=()):
    """["kind in file:line"] of the private things in (path, line number, text) lines; names of private files are (path, 0, path)."""
    rx, values = _own_values(config._parsed(config.active_path()) if cfg is None else cfg)
    lines, out = list(lines), []
    hidden = lambda path: any(fnmatch.fnmatchcase(path, p) and ("/" in p or "/" not in path) for p in private_files)
    def kind(path, text, after=""):
        if look := _look(text, after): return look
        hit = rx and rx.search(text.lower())
        own = values[hit[0]] if hit else ""
        return "" if own not in ("server address", "key file name") and hidden(path) else own
    named = {path for path, n, _ in lines if n == 0 and kind(path, path)}
    for (path, n, text), (path2, n2, text2) in zip(lines, lines[1:] + [("", 0, "")]):
        if k := kind(path, text, text2 if n and path2 == path and n2 == n + 1 else ""):
            out.append(f"{k} in " + ("the name of a file" if n == 0 else f"{'a file whose name is private' if path in named else path}:{n}"))
    return list(dict.fromkeys(out))


def found(repo, base, ref, cfg=None, private_files=()):
    """["kind in file:line"] of the private things ref adds to base. private_files: patterns of files that are never published, where names from the config may stand
    (addresses, logins and keys may not); one without a slash means the top folder. A diff git cannot make finds nothing: the scan never holds a branch by failing."""
    return found_in_lines(added_lines(repo, base, ref), cfg=cfg, private_files=private_files)
