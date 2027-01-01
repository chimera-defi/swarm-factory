"""Build the public copy of this repository and refuse it when anything private is in it.
Two kinds of rule: what a private thing looks like (an address, a key path, a private key), which needs no configuration, and the values of this
installation's own config file and box.env, compared in every spelling. A finding is printed as kind and file:line, never as the value itself."""
import bisect
import fnmatch
import ipaddress
import json
import os
import pathlib
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

from swarm.core import config, paths, privacy, settings

PUBLIC_PATHS = ("docs/*", "examples/*", "skills/*", "src/*", "tests/*", ".github/*", "scripts/*.sh", "scripts/swarm-land", "scripts/box/*.sh", "scripts/box/jobtypes.list",
                "scripts/box/mirror_sync.py", "scripts/box/*.example", "LICENSE", "README.md", "SECURITY.md", "CONTRIBUTING.md", ".gitignore", ".gitattributes", ".python-version",
                "pyproject.toml", "uv.lock", "swarm")
PRIVATE_LIST = "scripts/export.private"   # path patterns this repository tracks and never publishes; not published itself
BAD_FILES = re.compile(r"(?i)(?:^|/)(?:[^/]*\.(?:env|key|pem|p12|pfx|kdbx)|\.env[^/]*|known_hosts|authorized_keys|id_(?:rsa|dsa|ecdsa|ed25519)|[^/]*(?:todo|ledger)[^/]*\.(?:md|tsv|csv|txt))$")

NAMED = "private value (export.private)"   # a word the user forbids: also found inside a compound such as word-desk or word_2
PLAIN_KEYS = privacy._PLAIN_KEYS | {"id_rsa.pub"}
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32", "3fff::/20")]
PLAIN_ADDRESSES = {"169.254.169.254", "255.255.255.255", "1.2.3.4", "1.1.1.1", "8.8.8.8"}   # every cloud's metadata service; broadcast; the counting placeholder; public name servers
VERSION = re.compile(r"(?:[=<>~]=|\bversion[\s:=\"']{1,3})\s*$", re.I)   # pkg==4.1.2.3 is a release number
IPV4 = re.compile(r"(?<![\w.])(?<!\d-)(?:[a-z][\w-]*\.)*?(\d{1,3}([.-])\d{1,3}(?:\2\d{1,3}){2})(?!\d|[.-]\d|/\d)", re.I)
IPV4_NAMED = re.compile(r"(?<=[a-z][.-])(\d{1,3}([.-])\d{1,3}(?:\2\d{1,3}){2})(?!\d|[.-]\d)", re.I)   # static.A.B.C.D.host, ip-A-B-C-D
IPV6 = re.compile(r"(?<![\w:.])(?:[0-9a-f]{1,4}:+){2,7}[0-9a-f]{0,4}(?![\w:])", re.I)
NUMBER_ADDRESS = re.compile(r"(?:://|\w@|(?:ip_address|IPv4Address|inet_ntoa)\(\s*[\"']?)(0x[0-9a-f]{8}|\d{8,10})(?!\w)", re.I)
INTERNAL_HOST = re.compile(r"(?<![\w.-])(?:[a-z0-9][\w-]*\.)+(?:internal|intranet|corp|lan|home\.arpa|ts\.net)(?![\w(-]|\.\w)", re.I)
KEY_FILE = re.compile(r"(?<!\w)\.ssh/+([\w.-]*\w)")
KEY_PATH = re.compile(r"(?<![\w.-])((?:~|\$HOME|\.{1,2}|(?:keys?|ssh)(?=/))?(?:/[\w.@+-]+)*/id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?)(?![\w.-])")
KEY_BLOCK = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----(?:\\n|[\s\"'+,])*[A-Za-z0-9+/=]{16,}")
HOME_PATH = re.compile(r"/(?:home|Users)/(?!(?:\w+/)?[<{$*]|\.)[\w.-]+|/jobs/[\w.-]+/home(?:\.[\w.-]+)?\b|~/\.sessions/[\w.-]+|(?:HOME|home\(\))\s*[/+]\s*[\"']/?\.sessions/[\w.-]+|\.sessions/launcher[-]ledger")
PLAIN_HOMES = {"/home/you", "/home/user", "/home/dev", "/home/me", "/Users/you"}
EMAIL = re.compile(r"[\w.%+-]{2,}@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b")
PLAIN_EMAIL_HOSTS = {"example.com", "example.org", "example.net", "example.test"}   # reserved: nobody can own an address there
PLAIN_EMAILS = {"git@github.com", "git@gitlab.com", "noreply@anthropic.com", "noreply@deepseek.com", "owner@users.noreply.github.com", "123+owner@users.noreply.github.com",
                "9+someone@users.noreply.github.com", "devin-ai-integration@users.noreply.github.com"}
LINK = re.compile(r"\]\(([^)\s#?]+)")
TEXT = r"[rbfu]{0,2}(?:\"[^\"\n]*\"|'[^'\n]*')"
SPLIT = re.compile(TEXT + r"(?:\s*(?:\\\n\s*)?[+/,]?\s*" + TEXT + r")+", re.I)
PIECE = re.compile(r"([+/,]?)\s*[rbfu]{0,2}(?:\"([^\"\n]*)\"|'([^'\n]*)')", re.I)

# Config values that describe a provider or a limit, not an installation. Every other value is compared.
PUBLIC_KEYS = re.compile(r"^(?:kinds|limits|frames|schedule|prices|groom|quota|bounds|export|brief|fill|templates|tick\.offload_heavy_re|tidy\.tmp_globs|media\.(?:default_models|price_units)"
                         r"|landing\.(?:hold\.until|requirements_file|scan_private_files|visual_proof)|ops\.(?:addons|due_\w+|units)|repos\.public|sandbox\.(?:provider|ssh\.pools)|verify\.preflight"
                         r"|site\.(?:automated_prefixes|noop_ok_prefixes|supply_words)"
                         r"|agent37\.box_types|lanes\.[^.]+\.(?:tool|cost|models?|light_model|fast_model|keep_pins|meter|gateway|privacy|billing|only|pool|reset|options|variant|effort|boost"
                         r"|tiers|trailer|trailer_by_model|windows|plan_period|provider|label|quota_windows|free_models|service_tier|spotlight))(?:\.|$)")
COMMAND_KEYS = re.compile(r"_cmd$|_install$|^site\.passthrough|^landing\.tests|^review\.ask_cmd")
NAME_KEYS = {"site.owners", "site.desks", "site.retired", "site.supply_only", "landing.tests"}   # objects whose keys are names too
REPO_KEYS = {"repos.private", "repos.extra_private", "repos.unowned"}
PLAIN_WORDS = {"host", "server", "localhost", "127.0.0.1", "agents", "user", "root", "swarm", "home", "true", "false", "none", "main", "master", "test", "tests", "secrets", "swarm-", "-swarm"}
BIN_DIRS = (".local/bin", "/usr/bin", "/usr/local/bin", "/bin")   # where a tool stands says nothing; its name may
PLAIN_TAILS = {".claude/CLAUDE.md", ".local/bin", ".local/state", "workspace", "secrets",
               "workspace/project"}   # the example repo of the docs, so a config copied from them names nothing


class Refused(Exception):
    pass


def _host(value):
    """user@host, host:port, ssh://host:port/ and [v6]:port all name one host."""
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", str(value or "").strip(), flags=re.I).split("/")[0].split("@")[-1]
    if m := re.match(r"^\[([^\]]+)\]", v): return m.group(1)
    return v.split(":")[0] if v.count(":") == 1 else v


def _address(text):
    try: return ipaddress.ip_address(text)
    except ValueError: return None


def _spellings(address):
    """A configured address as someone may write it: dotted, dashed, both reversed, as a number, in hex, inside IPv6."""
    a = _address(address)
    if a is None or a.version == 6: return {address} | ({a.compressed, a.exploded} if a else set())
    octets, n = str(a).split("."), int(a)
    return {s.join(o) for s in (".", "-", ",", ", ") for o in (octets, octets[::-1])} | {
        str(n), f"0x{n:08x}", f"{n:08x}", f"{n >> 16:x}:{n & 0xffff:x}", ".".join(hex(int(o)) for o in octets)}


def _leaves(node, key=""):
    """(key path, text) of every string in the config, and the names used as object keys."""
    if isinstance(node, dict):
        for k, v in node.items():
            if key in NAME_KEYS: yield key, str(k)
            yield from _leaves(v, f"{key}.{k}" if key else str(k))
    elif isinstance(node, list):
        for v in node: yield from _leaves(v, key)
    elif isinstance(node, str) and node.strip():
        yield key, node.strip()


def _path_forms(value, home):
    """A private path as code may spell it, and its file name when that is distinctive."""
    full = os.path.expanduser(value).rstrip("/")
    tail = full[len(home) + 1:] if full.startswith(home + "/") else ""
    own = (str(config.active_path()), f"{home}/.config/crss/{config.ROUTING_NAME}")   # where the config lives is documented, what is in it is not
    if tail in PLAIN_TAILS or any(o.startswith(full) for o in own) or (not tail and full.count("/") < 2) or full == home: return set()
    base = os.path.basename(full)
    named = {base} if re.search(r"[-_]", base) and len(base) >= 8 or ".ssh/" in full or base.endswith((".key", ".pem")) else set()
    if (os.path.dirname(tail) or os.path.dirname(full)) in BIN_DIRS: return named
    top = tail.split("/")[0]
    if "-" in top and "/" in tail and not top.startswith("."): named.add(top)   # a folder of its own under the home
    return ({full, "~/" + tail, tail} if "/" in tail or named else {full} if not tail else {"~/" + tail}) | named


def private_values(cfg, env_text=""):
    """{value: kind} of everything this installation calls its own, from its config and its box.env files."""
    out, home = {}, os.path.expanduser("~")
    plain = PLAIN_WORDS | {str(v).lower() for v in settings.get("export.public", cfg)}
    plain |= {os.path.basename(str(v).rstrip("/")).lower() for v in (cfg.get("repos") or {}).get("public") or []}
    remote = str(settings.get("export.remote", cfg) or "")   # the public copy's repo name is public by definition
    if remote: plain.add(re.sub(r"\.git$", "", re.split(r"[/:]", remote.rstrip("/"))[-1]).lower())
    plain |= {str(n).lower() for n in cfg.get("lanes") or {}}   # a lane is named after a public product
    plain |= {str(n).lower() for n in cfg.get("kinds") or {}}   # the kinds of work: build, review, scan
    plain |= {word for key in settings.SETTINGS for word in key.split(".")} | set(config.SITE_NEUTRAL)   # the names of the settings themselves
    example = paths.CODE / "examples" / "routing.example.json"   # what the published example says is public
    if example.is_file(): plain |= {str(v).lower() for _, v in _leaves(json.loads(example.read_text()))}
    for default, _ in settings.SETTINGS.values(): plain |= {t for _, t in _leaves(default) if re.fullmatch("[a-z]+", t)}

    def add(value, kind):
        value = str(value).strip().strip("\"'")
        if len(value) >= 4 and value.lower() not in plain and value not in PLAIN_KEYS and re.search(r"[A-Za-z]{2}|\d{7}|\d\W\d", value) \
                and not re.fullmatch(r"20\d\d-\d\d-\d\d(?:[T ][\d:.Z+-]*)?", value): out.setdefault(value, kind)

    def host(value, kind):
        for spelling in _spellings(_host(value)): add(spelling, kind)
        user = value.split("://")[-1].rpartition("@")[0]
        if re.search(r"[\d_-]", user): add(user, kind)   # a login like "builder" is an ordinary word; its home folder is found by its look

    def one(value, kind, words=True):
        value = re.sub(r"^file:", "", value)
        if value.startswith("env:") or re.fullmatch(r"[{<].*[}>]", value): return
        if value.startswith(("~", "/")) and not re.search(r"\s", value):
            for form in _path_forms(value, home): add(form, kind)
        elif "://" in value:
            for part in re.split(r"[/?&=]", value.split("://", 1)[1])[1:]:   # a public API's address may carry an account id
                if len(part) >= 10 and re.search(r"\d", part) and re.search(r"[A-Za-z]", part): add(part, kind)
        elif words: add(value, kind)
        for m in list(IPV4.finditer(value)) + list(IPV4_NAMED.finditer(value)): host(m.group(1).replace("-", "."), kind)

    for key, value in _leaves(cfg):
        if PUBLIC_KEYS.search(key): continue
        kind = "private value (" + ".".join(key.split(".")[:2 if not key.startswith("lanes.") else 1]) + ")"
        if key in ("sandbox.ssh.host", "site.box_host"): host(value, kind)
        elif key in ("sandbox.ssh.key", "site.box_key"): add(os.path.basename(value), kind)
        elif key in REPO_KEYS: add(re.sub(r"\.git$", "", re.split(r"[/:]", value.rstrip("/"))[-1]), kind)
        elif COMMAND_KEYS.search(key):
            for token in value.split(): one(token, kind, words=False)
        else: one(value, kind)
        if key == "site.owners" or key in ("site.desks", "site.base_owners", "site.first_jobs"): add(f"{value}-desk", kind)
    for line in env_text.splitlines():
        name, eq, value = line.strip().partition("=")
        if not eq or line.lstrip().startswith("#"): continue
        for token in shlex.split(value.strip().strip("()"), comments=True):
            if token.startswith("-") or re.fullmatch(r"\w+=\w+", token) or token == "ssh": continue
            one(token, "private value (env file)")
            if "@" in token or re.search(r"\.\w", token) and "/" not in token: host(token, "private value (env file)")
    for value in settings.get("export.private", cfg) + (os.environ.get("SWARM_EXPORT_PRIVATE_NAMES") or "").split():
        if value := str(value).strip(): out[value] = NAMED   # the user said so: never too short or too common
    ssh = pathlib.Path(home, ".ssh")
    for p in ssh.iterdir() if ssh.is_dir() and os.access(ssh, os.R_OK) else ():
        if p.is_file(): add(p.name, "ssh key file name")
    return out


def _user_names():
    names = {os.environ.get("USER") or "", os.path.basename(os.path.expanduser("~"))}
    try: names.add(pwd.getpwuid(os.getuid()).pw_name)
    except KeyError: pass
    return {n for n in names if len(n) >= 3 and not re.fullmatch(r"job\d+|root|swarm|user|runner", n)}


def _joined(text):
    """(offset, text, is a list) of every string written in pieces, put back together: "a" + "b", "a" / "b", "a" "b", and lists as a path and as an address."""
    for m in SPLIT.finditer(text):
        parts = [(op, a or b) for op, a, b in PIECE.findall(m.group(0))]
        listed = any(op == "," for op, _ in parts[1:])
        for comma in ("",) if not listed or all(re.fullmatch(r"[\d.]*\.[\d.]*", s) for _, s in parts[:-1]) else (".",) if all(s.isdigit() for _, s in parts) else ("/",):
            yield m.start(), parts[0][1] + "".join(({"/": "/", ",": comma}.get(op, "")) + s for op, s in parts[1:]), listed


def _private_address(text):
    text = text.replace("-", ".")
    a = _address(".".join(str(int(o)) for o in text.split(".")) if re.fullmatch(r"\d+(?:\.\d+){3}", text) else text)   # tools read an octet with a leading zero as well
    if a is None or str(a) in PLAIN_ADDRESSES: return False
    if a.version == 6 and not (int(a) >> 125 == 1 or int(a) >> 121 == 0x7e or a.is_link_local): return False   # clock times and code parse as IPv6
    return not (a.is_loopback or a.is_unspecified or a.is_multicast or a.is_reserved or any(a in n for n in DOC_NETS if n.version == a.version) or a.version == 4 and int(a) < 1 << 24)


def _shapes(text):
    """(kind, start, end) of everything that is private by its look."""
    for rx in (IPV4, IPV4_NAMED):
        for m in rx.finditer(text):
            if _private_address(m.group(1)) and not VERSION.search(text, max(0, m.start(1) - 20), m.start(1)): yield "network address", *m.span(1)
    for m in IPV6.finditer(text):
        if _private_address(m.group(0)): yield "network address", *m.span()
    for m in NUMBER_ADDRESS.finditer(text):
        n = int(m.group(1), 16 if m.group(1)[1:2] in "xX" else 10)
        if 1 << 24 <= n < 1 << 32 and _private_address(str(ipaddress.ip_address(n))): yield "network address", *m.span(1)
    for m in INTERNAL_HOST.finditer(text): yield "internal host name", *m.span()
    for m in KEY_FILE.finditer(text):
        if m.group(1) not in PLAIN_KEYS: yield "ssh key file name", *m.span(1)
    for m in KEY_PATH.finditer(text):
        if "/.ssh/" not in m.group(1): yield "ssh key file name", *m.span(1)
    for m in KEY_BLOCK.finditer(text): yield "private key", *m.span()
    for m in HOME_PATH.finditer(text):
        if m.group(0) not in PLAIN_HOMES: yield "home path", *m.span()
    for m in EMAIL.finditer(text):
        host = m.group(0).lower().split("@")[1]   # an address of numbers is judged as an address above
        if ".".join(host.split(".")[-2:]) not in PLAIN_EMAIL_HOSTS and not host.replace(".", "").isdigit() and m.group(0) not in PLAIN_EMAILS: yield "email", *m.span()


def whole(value, kind=""):
    """The pattern that finds a value: an address may follow a word ("ip-A-B-C-D"), a name must stand alone, a prefix may go on."""
    if kind == NAMED: return r"(?<![^\W_])" + re.escape(value) + r"(?![^\W_])"
    return (r"(?<!\d)" if re.fullmatch(r"[\d.,\s-]+", value) else r"(?<![\w-])") + re.escape(value) + ("" if value.endswith(("-", "/")) else r"(?![\w-])")


class Scanner:
    def __init__(self, values):
        self.values = [(v.lower(), re.compile(whole(v, kind), re.I), kind) for v, kind in values.items()]
        users = "|".join(map(re.escape, sorted(_user_names()))) or r"(?!)"
        self.login = re.compile(rf"(?<![\w.-])(?:{users})@(?!example\.)[\w.-]+", re.I)

    def text(self, text):
        """(kind, start, end) of every finding in one text."""
        yield from _shapes(text)
        yield from (("login of this machine", *m.span()) for m in self.login.finditer(text))
        low = text.lower()
        for value, rx, kind in self.values:
            if value in low: yield from ((kind, *m.span()) for m in rx.finditer(text))

    def lines(self, text):
        """(kind, line) of every finding in a file's text, split strings put together as well."""
        breaks = [i for i, c in enumerate(text) if c == "\n"]
        line = lambda pos: bisect.bisect_left(breaks, pos) + 1
        found = {(kind, line(start)) for kind, start, _ in self.text(text)}
        for pos, joined, listed in _joined(text):   # a list of words is no e-mail or home folder
            found |= {(kind, line(pos)) for kind, _, _ in self.text(joined) if not (listed and kind in ("email", "home path", "login of this machine"))}
        return found

    def masked(self, rel):
        """A path as a finding may name it: a path can be the leak itself."""
        spans = [(s, e) for _, s, e in self.text(rel)]
        return "".join("*" if any(s <= i < e for s, e in spans) else c for i, c in enumerate(rel))

    def tree(self, out):
        """Findings of a whole directory, as "kind in file:line"."""
        bad = set()
        for p in sorted(out.rglob("*")):
            rel = p.relative_to(out).as_posix()
            shown = self.masked(rel)
            bad |= {(shown, 0, kind) for kind, _, _ in self.text(rel)}
            if p.is_dir() and not p.is_symlink(): continue
            if BAD_FILES.search(rel): bad.add((shown, 0, "file that is never published"))
            text = os.readlink(p) if p.is_symlink() else p.read_bytes().decode("utf-8", "replace")
            bad |= {(shown, 0 if "\0" in text[:8192] else n, kind) for kind, n in self.lines(text)}
            if "\0" in text: bad |= {(shown, 0, kind) for kind, _ in self.lines(text.replace("\0", ""))}   # UTF-16
            if rel == "README.md" or rel.startswith("docs/") and rel.endswith(".md"):
                bad |= {(shown, n, "dead link") for n, t in enumerate(text.splitlines(), 1) for m in LINK.findall(t)
                        if not re.match(r"[a-z]+:|//", m) and not (p.parent / m).exists()}
        return [f"{kind} in {rel}:{n}" for rel, n, kind in sorted(bad)]


def gitleaks(out):
    """Findings of the token scanner; no exemption for any folder. Refuses when it is missing or its report cannot be trusted."""
    if not shutil.which("gitleaks"): raise Refused("gitleaks not found: refusing")
    with tempfile.NamedTemporaryFile(suffix=".json") as report:
        rc = subprocess.run(["gitleaks", "detect", "--no-git", "--source", str(out), "--report-format", "json", "--report-path", report.name, "--redact"],
                            capture_output=True).returncode
        raw = pathlib.Path(report.name).read_text()
    if rc > 1 or (rc and not raw): raise Refused(f"gitleaks failed (exit {rc})")
    try: found = json.loads(raw or "[]")
    except ValueError: raise Refused("gitleaks report is unreadable or malformed") from None
    if not isinstance(found, list) or not all(isinstance(f, dict) for f in found): raise Refused("gitleaks report has an unexpected shape")
    if rc and not found: raise Refused("gitleaks reported leaks but its report is empty")
    top = os.path.realpath(out)
    return [f"secret ({f.get('RuleID') or 'gitleaks'}) in {os.path.relpath(os.path.realpath(os.path.join(top, f.get('File') or '')), top)}:{f.get('StartLine') or 0}" for f in found]


def scanner(env_text="", strict=False):
    """The scanner for this installation. Without its private config the names cannot be checked: a strict run refuses."""
    cfg = config._parsed(config.active_path())
    values = private_values(cfg if isinstance(cfg, dict) else {}, env_text)
    if not any("private value" in kind and "env file" not in kind for kind in values.values()):   # an env file does not stand in for the config
        print("export: the private config is missing or names nothing: private names were not checked", file=sys.stderr)
        if strict: raise Refused("a publishing run needs the private config")
    return Scanner(values)


def check(out, env_text="", strict=False):
    """Every finding in a directory that is about to be published."""
    return gitleaks(out) + scanner(env_text, strict).tree(pathlib.Path(out))


def _git(repo, *args):
    """Read archive bytes and turn nonzero exits into export refusals."""
    from swarm.core.landing import state as landing_state
    r = landing_state.git_proc(repo, *args, text=False)
    if r.returncode: raise Refused("git " + args[0] + ": " + r.stderr.decode("utf-8", "replace").strip()[-300:])
    return r.stdout


def private_env(repo, ref):
    """The text of every *.env file of the repository: tracked at ref, or on disk beside the box scripts."""
    names = [n for n in _git(repo, "ls-tree", "-r", "-z", "--name-only", ref).decode().split("\0") if n.endswith(".env")]
    return "\n".join([_git(repo, "show", f"{ref}:{n}").decode("utf-8", "replace") for n in names]
                     + [p.read_text(errors="replace") for p in pathlib.Path(repo, "scripts", "box").glob("*.env")])


def export(repo, ref, out):
    """Copy the public files of ref into out. A tracked path on neither list stops the export."""
    names = [n for n in _git(repo, "ls-tree", "-r", "-z", "--name-only", ref).decode().split("\0") if n]
    listed = _git(repo, "show", f"{ref}:{PRIVATE_LIST}").decode() if PRIVATE_LIST in names else ""
    private = [PRIVATE_LIST] + [line.split("#")[0].strip() for line in listed.splitlines() if line.split("#")[0].strip()]
    match = lambda name, patterns: any(fnmatch.fnmatchcase(name, p) for p in patterns)
    files = []
    for n in names:
        if match(n, private): continue
        if match(n, PUBLIC_PATHS): files.append(n)
        elif "/" in n or not n.endswith(".md"): raise Refused(f"tracked path is neither exported nor on the private list: {n}")   # other notes at the top stay private
    if not files: raise Refused("nothing matched the allowlist")
    tar = subprocess.run(["tar", "-xf", "-", "-C", str(out)], input=_git(repo, "archive", "--format=tar", ref, "--", *(f":(literal){f}" for f in files)))
    if tar.returncode: raise Refused("tar failed")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: export.sh OUTDIR", file=sys.stderr); return 2
    out = pathlib.Path(argv[0])
    repo, ref = os.environ.get("SWARM_EXPORT_REPO") or paths.CODE, os.environ.get("SWARM_EXPORT_REF") or "main"
    if out.exists() and any(out.iterdir()):
        print("export: output directory is not empty", file=sys.stderr); return 2
    try:
        if not shutil.which("gitleaks"): raise Refused("gitleaks not found: refusing")
        out.mkdir(parents=True, exist_ok=True)
        export(repo, ref, out)
        bad = check(out, private_env(repo, ref), bool(os.environ.get("SWARM_EXPORT_STRICT")))
    except Refused as e: bad = [str(e)]
    for line in bad: print("export: " + line, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
