"""Keys in, keys out of text: `env:`/`file:` refs resolved once and never printed, scrubbed from logs and env copies."""
import base64
import os
import pathlib
import re

from swarm.core.paths import ROOT

BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----", re.S)
GH_TOKEN = re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")
_KEYS = {}


def file_value(text):
    """Value from a secrets file: the whole raw token (it may carry base64 '=' padding) or NAME=value.
    Only NAME=value with a real value is unwrapped, so padding at the end of a token is kept."""
    text = text.strip()
    if text.startswith("-----BEGIN"): return text.strip("\"'")
    name, sep, val = text.partition("=")
    val = val.strip()
    if sep and val and not re.fullmatch(r"=+", val):
        return val.strip("\"'")
    if sep and not val and re.fullmatch(r"[A-Z][A-Z0-9_]*", name.strip()):
        return ""
    return text.strip("\"'")


def _secrets_dir():
    return pathlib.Path(os.environ.get("SWARM_SECRETS_DIR") or (ROOT / "secrets"))


def dir_values():
    """Every key file in the secrets dir, loaded or not: one-line values and PEM keys, never printed.
    Notes, logs and other multi-line files are not keys; short values are left out, as in pools.key_forms."""
    out = []
    try: paths = list(_secrets_dir().iterdir())
    except OSError: return out
    for p in paths:
        try:
            if not p.is_file() or p.name.startswith(".") or p.stat().st_size > 4096: continue
            v = file_value(p.read_text())
        except (OSError, UnicodeDecodeError): continue
        if len(v) > 11 and ("\n" not in v or v.startswith("-----BEGIN")): out.append(v)
    return out


def get(ref):
    """One key by reference: env:NAME reads the variable, file:NAME reads the secrets dir (or an absolute path).
    A missing ref is None and is never cached; values are never printed."""
    if not ref:
        return None
    if ref in _KEYS:
        return _KEYS[ref]
    kind, _, name = ref.partition(":")
    if kind == "env":
        value = os.environ.get(name)
    elif kind == "file":
        p = pathlib.Path(name).expanduser()
        if not p.is_absolute():
            p = _secrets_dir() / p
        try:
            value = file_value(p.read_text())
        except OSError:
            value = None
    else:
        value = None
    if value:
        _KEYS[ref] = value
    return value


def _variants(value):
    raw = value.encode()
    b64 = base64.b64encode(raw).decode()
    out = {b64, b64.rstrip("=")}
    safe = base64.urlsafe_b64encode(raw).decode()
    out |= {safe, safe.rstrip("=")}
    out.add("\n".join(b64[i:i + 76] for i in range(0, len(b64), 76)))
    return {v for v in out if v}


def _known():
    return [v for v in _KEYS.values() if v]


def known_values():
    """Every loaded and secrets-dir key value, never printed."""
    return _known() + dir_values()


def env_secret_values(env):
    """CMD_ZDR=1 is a public boolean flag. Preserve even short keys in all other fields."""
    return [str(v) for k, v in (env or {}).items() if v and (k, str(v)) != ("CMD_ZDR", "1")]


def _all_variants(values):
    out = set()
    for v in values:
        out |= _variants(v)
    return out


def scrub(text, refs=None, values=None):
    """Remove every known key from text: plain, base64-wrapped and whole PEM blocks that carry one; GitHub tokens by shape."""
    values = ([get(r) for r in refs] if refs is not None else _known() + dir_values()) + list(values or ())
    values = [v for v in dict.fromkeys(values) if v]
    if not text:
        return text
    if values:
        variants = _all_variants(values)
        for block in BLOCK.findall(text):
            if any(v in block for v in values) or any(x in block for x in variants):
                text = text.replace(block, "")
        for v in values:
            text = text.replace(v, "[redacted]")
            for variant in _variants(v):
                text = text.replace(variant, "[redacted]")
    return GH_TOKEN.sub("[redacted]", text)
