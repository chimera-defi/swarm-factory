"""What a brief or prompt may be shown to: private markers, repo privacy and redaction of literal keys/tokens.
Stdlib plus swarm.core.secrets; the config loader and the routing file path arrive through configure(), never an import."""
import functools
import os
import pathlib
import re

from swarm.core import config as _config
from swarm.core import secrets as _secrets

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


# Private markers a brief or "swarm ask" prompt may hold: one stdlib-re family per row.
# A hit marks the text private; names only are ever reported, never the matched value.
PRIVACY_MARKERS = (
    ("operator-chat", re.compile(r"(?i)\boperator[ -]chat\b")),
    ("telegram", re.compile(r"(?i)\btelegram\b")),
    ("money-figure", re.compile(r"(?:\$|\u20ac|\u00a3)\s?\d[\d,]*(?:\.\d+)?|\b\d{1,3}(?:,\d{3}){2,}\b")),
    ("money-word", re.compile(r"(?i)\b(?:cash|nav|balances?|positions?|stakes?|aum|equity|pnl|notional|collateral)\b(?![A-Za-z0-9-])[^\n]{0,40}?\d[\d,.]*")),
    ("broker-number", re.compile(r"(?i)\b(?:ibkr|questrade|interactive\s+brokers?)\b[^\n]{0,60}?\d|\bU\d{6,}\b|\baccount\s*(?:no|number|#|num)?\s*[:=]?\s*#?\d[\d\- ]{6,}\b")),
    ("wallet", re.compile(r"\b0x[a-fA-F0-9]{40}\b|\b[13][a-km-zA-HJ-NP-Z1-9]{25,34}\b")),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")),
    ("key-token", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}|(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}|(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{10,}|(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{8,}|(?<![A-Za-z0-9])(?:github_pat_[A-Za-z0-9_]{20,}|AIza[A-Za-z0-9_-]{30,}|hf_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{15,}|xai-[A-Za-z0-9]{20,}|fw_[A-Za-z0-9]{16,}|npm_[A-Za-z0-9]{30,})|(?i:\bbearer\s+)(?=[A-Za-z0-9._-]*\d)[A-Za-z0-9._-]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    # NAME = VALUE with a literal value: OPENAI_API_KEY=…, "password": "…". A path, a call, a dotted or upper-case name is where a key is, not a key.
    ("key-assign", re.compile(r"(?:(?i:(?:api[_-]?key|secret(?:[_-]access[_-]key)?|passphrase|private[_-]?key|access[_-]?key(?:[_-]?id)?|token|password|passwd))[\"'`]?\s{0,3}(?:[:=]|=>)\s{0,3}|\b(?i:api[_ -]?key|secret(?:[_ -]?key)?|passphrase|private[_ -]?key|access[_ -]?token|auth[_ -]?token|password)\b[^\n:=]{0,30}[:=]\s{0,3})[\"'`]?(?=[A-Za-z0-9_\-+/=]*\d)(?=[\d_\-+/=]*[A-Za-z])(?![~/.$]|[A-Z][A-Z0-9_]*\b(?![\-+/=])|[\w-]*(?:/[\w-]+)*\.\w|\w+\()[A-Za-z0-9_\-+/=]{12,}")),
    ("jwt", re.compile(r"(?i)\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")),
    ("secret-path", re.compile(r"(?:~|/home/[^/\s]+)/secrets\b|(?:~|/home/[^/\s]+)/(?:[\w.-]+/)*priv_reports\b|(?<![\w./-])(?:\./)?priv_reports/|~/agent-memory/agents/[^/\s]+/private|agent-memory/agents/[^/\s]+/private" + "".join("|" + p for p in _config.site("private_paths")))),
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


def privacy_scan(text, conf=None):
    """[(line number, marker name)] every private marker in brief/prompt text, in order; values are never returned.
    A repo listed private or extra_private in the config, named as a path in the text, counts as private."""
    rx = private_repo_marker(conf)
    return list(_privacy_scan(text or "", rx.pattern if rx else ""))


@functools.lru_cache(maxsize=1024)   # every lane thread scans every queued brief on every look
def _privacy_scan(text, repo_pat=""):
    markers = PRIVACY_MARKERS if not repo_pat else (*PRIVACY_MARKERS, ("private-repo", re.compile(repo_pat)))
    out = []
    for i, line in enumerate(text.split("\n"), 1):
        for name, rx in markers:
            if rx.search(line):
                out.append((i, name))
    return tuple(out)


def privacy_unsafe(text):
    """[(line number, marker name)] the hits that are a literal key/token: reject, never auto-fix."""
    return [(ln, n) for ln, n in privacy_scan(text) if n in PRIVACY_UNSAFE]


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
        for name, rx in PRIVACY_MARKERS:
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


def mark_private(text):
    """Auto-fix: carry the runner-honoured privacy header so public-only lanes refuse the brief, cwd notwithstanding."""
    text = text or ""
    if re.search(r"(?m)^privacy:[ \t]*private[ \t]*$", text):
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
