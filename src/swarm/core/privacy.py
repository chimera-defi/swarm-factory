"""What a brief or prompt may be shown to: private markers, repo privacy and redaction of literal keys/tokens.
Stdlib plus swarm.core.secrets; the config loader and the routing file path arrive through configure(), never an import."""
import functools
import ipaddress
import os
import pathlib
import re

from swarm.core import brief as _brief
from swarm.core import config as _config
from swarm.core import secrets as _secrets
from swarm.core import settings

_load = None   # () -> config dict; wired by the composition root (routing) at import
_path = None   # () -> routing file path; wired by the composition root at import


def configure(load=None, path=None):
    """Wire the two callbacks this module must not import: the config loader and the routing file path.
    A plain value is wrapped, so a test may pass either. Called once by routing, at import."""
    global _load, _path
    if load is not None:
        _load = load if callable(load) else (lambda: load)
    if path is not None:
        _path = path if callable(path) else (lambda: path)


_ADDRESS = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\d)|(?<![\w:.])(?:[0-9a-f]{1,4}:+){2,7}[0-9a-f]{0,4}(?![\w:])", re.I)
_LOGIN = re.compile(r"(?<![\w.+-])[\w.+-]+@\d{1,3}(?:\.\d{1,3}){3}|\b(?:ssh|scp|sftp|rsync)\b[^\n]*?(?<![\w.+-])[\w.+-]+@[\w-]+\.[\w.-]+")
_KEY_FILE = re.compile(r"\.ssh/([\w.-]*\w)")
_PLAIN_KEYS = {"authorized_keys", "known_hosts", "config", "id_ed25519", "id_rsa", "id_ed25519.pub", "example_key", "example_key.pub"}


def host_literals(line):
    """True when a line of code writes out a routable address, a user@address login or the name of an own ssh key."""
    def routable(s):
        try: a = ipaddress.ip_address(s)
        except ValueError: return False
        return a.is_global and not a.is_multicast
    return bool(_LOGIN.search(line)) or any(routable(s) for s in _ADDRESS.findall(line)) or any(k not in _PLAIN_KEYS for k in _KEY_FILE.findall(line))


# Private markers a brief or "swarm ask" prompt may hold: one stdlib-re family per row.
# A hit marks the text private; names only are ever reported, never the matched value. privacy.markers in the config adds more.
PRIVACY_MARKERS = (
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
    ("key-token", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}|(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}|(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{10,}|(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{8,}|(?<![A-Za-z0-9])(?:github_pat_[A-Za-z0-9_]{20,}|AIza[A-Za-z0-9_-]{30,}|hf_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{15,}|xai-[A-Za-z0-9]{20,}|fw_[A-Za-z0-9]{16,}|npm_[A-Za-z0-9]{30,})|(?i:\bbearer\s+)(?=[A-Za-z0-9._-]*\d)[A-Za-z0-9._-]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    # NAME = VALUE with a literal value: OPENAI_API_KEY=…, "password": "…". A path, a call, a dotted or upper-case name is where a key is, not a key.
    ("key-assign", re.compile(r"(?:(?i:(?:api[_-]?key|secret(?:[_-]access[_-]key)?|passphrase|private[_-]?key|access[_-]?key(?:[_-]?id)?|token|password|passwd))[\"'`]?\s{0,3}(?:[:=]|=>)\s{0,3}|\b(?i:api[_ -]?key|secret(?:[_ -]?key)?|passphrase|private[_ -]?key|access[_ -]?token|auth[_ -]?token|password)\b[^\n:=]{0,30}[:=]\s{0,3})[\"'`]?(?=[A-Za-z0-9_\-+/=]*\d)(?=[\d_\-+/=]*[A-Za-z])(?![~/.$]|[A-Z][A-Z0-9_]*\b(?![\-+/=])|[\w-]*(?:/[\w-]+)*\.\w|\w+\()[A-Za-z0-9_\-+/=]{12,}")),
    ("jwt", re.compile(r"(?i)\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")),
    ("secret-path", re.compile(r"(?:~|/(?:home|Users)/[^/\s]+)/(?:\.config/swarm/)?secrets\b|(?:~|/home/[^/\s]+)/(?:[\w.-]+/)*priv_reports\b|(?<![\w./-])(?:\./)?priv_reports/" + "".join("|" + re.escape(str(p)) for p in _config.site("private_paths")))),
)
PRIVACY_UNSAFE = {"key-token", "key-assign", "jwt"}   # a literal key/token cannot be made safe by marking private


def private_repo_names(conf=None):
    """Basenames of the config's repos.private repos and repos.extra_private paths (a repo listed private is never public)."""
    cfg = conf if conf is not None else (_load() if _load else {})
    repos = (cfg or {}).get("repos") or {}
    names = set()
    for key in ("private", "extra_private"):
        for p in repos.get(key) or []:
            s = str(p).strip().rstrip("/")
            if s:
                names.add(os.path.basename(os.path.normpath(os.path.expanduser(s))))
    return names


def private_repo_paths(conf=None):
    """Normalized absolute paths of the config's repos.private repos and repos.extra_private paths: a repo at or under one
    is never public (private wins over public/safe), the rule private_repo_names() states for a name in text. Relative
    entries resolve under repos.workspace, the same join the public/safe repo check uses."""
    cfg = conf if conf is not None else (_load() if _load else {})
    repos = (cfg or {}).get("repos") or {}
    ws = str(repos.get("workspace") or "").rstrip("/")
    out = set()
    for key in ("private", "extra_private"):
        for p in repos.get(key) or []:
            s = os.path.expanduser(str(p).strip()).rstrip("/")
            if not s:
                continue
            if not os.path.isabs(s) and ws:
                s = os.path.join(ws, s)
            out.add(os.path.normpath(s))
    return out


def _private_repo_rx(conf):
    names = private_repo_names(conf)
    if not names:
        return None
    return re.compile(r"(?<![\w.-])(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?![\w-])")


_REPO_RX_CACHE = (None, None, None)   # (routing path, mtime, compiled regex or None) for the conf=None default


def private_repo_marker(conf=None):
    """Regex matching a repos.private/repos.extra_private name as a path segment in text, or None when none is configured.
    conf=None reads the config through the injected loader, re-read only when the file's mtime changes, so a live edit lands."""
    global _REPO_RX_CACHE
    if conf is not None:
        return _private_repo_rx(conf)
    if _path is None or _load is None:
        return None
    path = pathlib.Path(_path())
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _REPO_RX_CACHE[:2] == (str(path), mtime):
        return _REPO_RX_CACHE[2]
    rx = _private_repo_rx(_load())
    _REPO_RX_CACHE = (str(path), mtime, rx)
    return rx


def markers(conf=None):
    """The built-in markers and the config's own (privacy.markers), as ((name, pattern), ...)."""
    own = settings.get("privacy.markers", conf)
    return (*PRIVACY_MARKERS, *((n, re.compile(p)) for n, p in own.items())) if own else PRIVACY_MARKERS


def privacy_scan(text, conf=None):
    """[(line number, marker name)] every private marker in brief/prompt text, in order; values are never returned.
    A repo listed private or extra_private in the config, named as a path in the text, counts as private."""
    rx = private_repo_marker(conf)
    return list(_privacy_scan(text or "", (*markers(conf), *([("private-repo", rx)] if rx else [])), _coauthor_required(text or "")))


def _coauthor_required(text):
    """True when an AGENTS.md of the brief's repo asks for a Co-Authored-By trailer."""
    if not (m := re.search(r"(?m)^cwd:[ \t]*(.+)$", text or "")): return False
    try: start = pathlib.Path(os.path.expanduser(m[1].strip())).resolve()
    except (OSError, ValueError): return False
    for d in (start, *start.parents):
        try: rules = (d / "AGENTS.md").read_text(errors="replace")
        except OSError: rules = ""
        if any(re.search(r"co-?authored?-?by", x, re.I) and not re.search(r"(?i)\b(?:do not|don't|does not|doesn't|never|must not|mustn't|should not|shouldn't|without|avoid)\b", x) for x in rules.splitlines()): return True
        if (d / ".git").exists(): return False
    return False


@functools.lru_cache(maxsize=1024)   # every lane thread scans every queued brief on every look
def _privacy_scan(text, marks, coauthor_rule=False):
    write_files = _brief.body_write_files(text)
    out = []
    for i, line in enumerate(text.split("\n"), 1):
        for name, rx in marks:
            for m in rx.finditer(line):
                coauthor = False
                if name == "email" and coauthor_rule and (ca := re.search(r"(?i)co-authored-by:", line)) and m.start() > ca.end():
                    between = line[ca.end():m.start()]
                    opened = between.rfind("<")
                    closed = between.find(">", opened + 1) if opened >= 0 else -1
                    after = line[m.end():]
                    if opened >= 0:
                        close_at = after.find(">")
                        coauthor = (closed < 0 and "@" not in between[opened:] and close_at >= 0
                                    and "<" not in after[:close_at] and "," not in after[:close_at])
                    else:
                        coauthor = ("<" not in between and ">" not in between and "@" not in between
                                    and re.fullmatch(r"[\sA-Za-z0-9._'\"-]*", between)
                                    and not after.lstrip().startswith("<"))
                tok = (m2[0][2:] if m2[0].startswith("./") else m2[0]) if name == "secret-path" and (m2 := _brief.FILE_TOKEN.match(line[m.start():])) else ""
                raw = re.match(r"[^\s,;()\[\]{}\"'`]+", line[m.start():])
                path_tok = raw[0] if raw else ""
                output_path = (name == "secret-path" and "priv_reports" in m.group(0) and not re.search(r"(^|/)\.\.($|/)", path_tok)
                               and (re.match(r"\s*output\s*:", line, re.I) or tok in write_files))
                if not coauthor and not output_path:
                    out.append((i, name)); break
    return tuple(out)


def privacy_unsafe(text):
    """[(line number, marker name)] the hits that are a literal key/token: reject, never auto-fix.
    Runs only those markers: the path patterns are quadratic on one very long line (a JSON data file), and a preflight scan
    over such a diff held the GIL for many minutes, which stopped every lane from claiming."""
    marks = tuple(m for m in markers() if m[0] in PRIVACY_UNSAFE)
    return list(_privacy_scan.__wrapped__(text or "", marks))


PRIVACY_REDACT = PRIVACY_UNSAFE   # marker names whose matched value is replaced before a brief or run file is written


def privacy_redact_markers(conf=None):
    """Marker names to redact (config privacy.redact); default the literal key/token set, an empty list redacts nothing."""
    names = ((conf or {}).get("privacy") or {}).get("redact")
    if names is None:
        return set(PRIVACY_REDACT)
    return {n for n in names if isinstance(n, str)}


PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)


def redact(text, conf=None):
    """Replace every configured key/token match with [redacted:<marker>] so a brief or run file never carries a literal secret;
    reuses the privacy_scan patterns, returns the text unchanged when nothing matches, and never returns the matched value."""
    names = privacy_redact_markers(conf)
    if not names or not text:
        return text or ""
    if "key-token" in names:   # a PEM block is one secret: the body between BEGIN and END must go too, not only the header line
        text = PEM_BLOCK.sub("[redacted:key-token]", text)
    out = []
    for line in text.split("\n"):
        for name, rx in markers(conf):
            if name in names:
                line = rx.sub(f"[redacted:{name}]", line)
        out.append(line)
    return "\n".join(out)


PRIVACY_HEADER = "privacy: private\n"

# One line appended to every prompt a public-only lane runs (jobs and `swarm ask --public`): no repo, no private file.
PUBLIC_ONLY_LINE = "Work only inside your worktree; do not read secrets, private repos, session ledgers or agent memory."


def public_only_line(public_only):
    """The worktree guard for a public-only lane (privacy != "any"), else ""."""
    return PUBLIC_ONLY_LINE if public_only else ""


def has_private_header(text):
    """True when the brief carries the exact `privacy: private` header line."""
    return bool(re.search(r"(?m)^privacy:[ \t]*private[ \t]*$", text or ""))


def private_path(path, conf=None):
    """True when path is, or is inside, a repo/path listed in repos.private or repos.extra_private."""
    s = str(path or "").strip()
    if not s:
        return False
    try:
        at = os.path.realpath(os.path.expanduser(s))
    except (OSError, ValueError):
        return False
    for p in private_repo_paths(conf):
        try:
            root = os.path.realpath(os.path.expanduser(p))
        except (OSError, ValueError):
            continue
        if at == root or at.startswith(root + os.sep):
            return True
    return False


def source_private(text="", paths=(), conf=None):
    """The shared source-privacy rule: an exact privacy header, the existing marker scan, or a private repo/path."""
    if has_private_header(text) or privacy_scan(text, conf):
        return True
    if isinstance(paths, (str, os.PathLike)):
        paths = (paths,)
    return any(private_path(p, conf) for p in paths or ())


def mark_private(text):
    """Auto-fix: carry the runner-honoured privacy header so public-only lanes refuse the brief, cwd notwithstanding."""
    text = text or ""
    if has_private_header(text):
        return text
    lines = text.split("\n")
    head_ok = lines and lines[0].startswith("cwd:") and len(lines) > 1 and lines[1].startswith("lane:")
    if not head_ok and not (lines and lines[0].strip() == "---"):
        return text   # not a brief we can place the header in; its own findings reject it
    if lines and lines[0].strip() == "---":   # frontmatter: the key goes inside, before the closing ---
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                lines.insert(i, PRIVACY_HEADER.rstrip("\n"))
                return "\n".join(lines)
        return text
    for i, line in enumerate(lines[:5]):
        if re.match(r"^lane:[ \t]*", line):
            lines.insert(i + 1, PRIVACY_HEADER.rstrip("\n"))
            return "\n".join(lines)
    lines.insert(2, PRIVACY_HEADER.rstrip("\n"))
    return "\n".join(lines)


def secret_value(text):
    """Value from a secrets file (raw token or NAME=value): delegated to swarm.core.secrets.file_value."""
    return _secrets.file_value(text)
