"""The one declared list of outside programs: what the swarm needs, what each adapter names, and the user's own tool list; presence and install lines."""
import os, pathlib, re, shutil, subprocess

from swarm.core import config, paths, settings, tools

SYSTEMD_FIX = ("no systemd user session: `systemd-run --user` does not work here; log in as your own user, or run "
               '`loginctl enable-linger "$USER" && systemctl --user start basic.target`')

# name, role (needed or optional), public install command, what is lost without it. A lane's program is not listed here: its adapter names it.
PROGRAMS = (
    ("git", "needed", "apt-get install -y git", "jobs cannot make worktrees, commit or merge"),
    ("uv", "needed", "curl -LsSf https://astral.sh/uv/install.sh | sh", "deploy cannot build a release environment"),
    ("python3", "needed", "uv python install 3.12", "nothing runs (3.12 or newer)"),
    ("systemd-session", "needed", 'loginctl enable-linger "$USER" && systemctl --user start basic.target', "jobs get no memory cap or timer, deploy is refused"),
    ("gh", "optional", "apt-get install -y gh", "GitHub helpers are off"),
    ("gitleaks", "optional", "apt-get install -y gitleaks", "secret scans of exports are off"),
    ("mergiraf", "optional", "cargo install --locked mergiraf", "conflicting merges need a person"),
    ("tmux", "optional", "apt-get install -y tmux", "tmux session detection is off"),
    ("zstd", "optional", "apt-get install -y zstd", "old logs are not archived"),
)
# how a row of the user's own tool list is installed, by its method; other methods have no command
BY_METHOD = {"apt": "apt-get install -y {src}", "npm": "npm install -g {src}", "pip": "python3 -m pip install {src}", "uv": "uv tool install {src}"}


def available(name):
    """The path of a program on PATH, or of an executable file named by path; else ""."""
    return shutil.which(os.path.expanduser(str(name))) or "" if name else ""


def systemd_user_ok():
    """True when the systemd user manager can start a transient scope for a job."""
    try:
        return subprocess.run(["systemd-run", "--user", "--scope", "-q", "true"], capture_output=True, timeout=15, stdin=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def session_missing(cli):
    """Why nothing can reach a session with this session command."""
    return f"session runner {cli} is not installed" if cli else "session runner is not installed: set site.session_cli to the command that lists and messages sessions"


def program(lane):
    """The program of this machine a lane's jobs run; "" when its adapter needs none or no adapters are loaded."""
    if not tools.ready(): return ""
    kind = tools.of(lane)
    return "" if kind.program == "-" else lane.get("bin") or kind.program or kind.name


def lane_missing(lane):
    """(program, how to install it) when a lane's program is not on this machine, else None."""
    name = program(lane or {})
    if not name or available(name): return None
    return name, tools.of(lane).install or f"put {name} on PATH, or set the lane's bin"


def _row(name, role, install, loss, cmd=""):
    return dict(name=name, role=role, install=install, loss=loss, cmd=cmd)


def own_rows():
    """Rows of the user's own tool list (sandbox.ssh.tools, format: scripts/box/tools.manifest.example)."""
    path = settings.path("sandbox.ssh.tools")
    try: lines = path.read_text(errors="replace").splitlines() if path else []
    except OSError: lines = []
    out = []
    for line in lines:
        cells = line.split("|", 4)
        if line.startswith("#") or len(cells) < 5 or cells[2] == "absent": continue
        name, _, method, src, cmd = cells
        out.append(_row(name, "optional", BY_METHOD.get(method, "").format(src=src), "listed in your own tool list", cmd))
    return out


def rows():
    """Every declared program once: the swarm's own, each adapter's (role lane), then the user's."""
    out = [_row(*r) for r in PROGRAMS]
    for name in tools.names() if tools.ready() else ():
        kind = tools.of(name)
        if prog := program({"tool": name}): out.append(_row(prog, "lane", kind.install, kind.loss or f"{name} lanes cannot run"))
    seen = {r["name"] for r in out}
    return out + [r for r in own_rows() if r["name"] not in seen]


def _version(row):
    """The version a present program states, else "" (no version command, or it says none)."""
    env_sh = paths.CODE / "scripts" / "box" / "env.sh"   # its version_of also runs the user's rows (pyver, sha256)
    if row["cmd"] and env_sh.is_file():
        argv = ["bash", "-c", '. "$1"; version_of "$2"', "_", str(env_sh), row["cmd"]]
    elif row["name"] == "systemd-session": argv = ["systemctl", "--version"]
    else: argv = [row["name"], "--version"]
    try: text = subprocess.run(argv, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError): return ""
    found = re.search(r"[0-9]+(?:\.[0-9]+)+|^[0-9a-f]{64}|[0-9]{2,}", text)
    return found[0][:16] if found else ""


def found(row):
    """(present, version)."""
    name = row["name"]
    if name == "systemd-session": ok = systemd_user_ok()
    elif name == "mergiraf": ok = bool(available(name) or available(config.site_path("mergiraf_bin")))
    else: ok = bool(available(name))
    version = _version(row) if ok or row["cmd"] else ""
    return ok or bool(row["cmd"] and version), version


def report():
    """One dict per declared program, plus the session runner: name, found, version, install, loss."""
    cli = settings.session_cli()
    out = [dict(row, **dict(zip(("found", "version"), found(row)))) for row in rows()]
    out.append(dict(_row("session-runner", "optional", "", "session: jobs, send, peek of a session and nudge are off"), found=bool(available(cli)), version=""))
    return [{k: r[k] for k in ("name", "role", "found", "version", "install", "loss")} for r in out]


def line(r):
    if r["found"]: return f"{r['name']:16} found {r['version'] or '-'}"
    how = r["install"] or ("set site.session_cli" if r["name"] == "session-runner" else "no public install command")
    return f"{r['name']:16} missing  install: {how}  without it: {r['loss']}"


def install(lanes, everything=False, dry=False):
    """The host installer: needed programs and those of the configured lanes (everything: all). Returns the number that failed."""
    wanted = {program(lane) for lane in lanes.values()}
    failed = 0
    for row in rows():
        if not (everything or row["role"] == "needed" or row["name"] in wanted) or found(row)[0]: continue
        cmd = row["install"]
        if not cmd: print(f"{row['name']}: no public install command, install it by hand"); continue
        if row["name"] == "systemd-session" and os.geteuid() == 0 and os.environ.get("SUDO_USER", "root") not in ("", "root"):
            cmd = ('uid=$(id -u -- "$SUDO_USER") && loginctl enable-linger "$SUDO_USER" && '
                   'runuser -u "$SUDO_USER" -- env XDG_RUNTIME_DIR="/run/user/$uid" '
                   'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" systemctl --user start basic.target')
        if os.geteuid() != 0 and cmd.startswith(("apt-get ", "loginctl ")): cmd = "sudo " + cmd
        print(f"install {row['name']}: {cmd}", flush=True)
        if not dry and subprocess.run(["bash", "-c", cmd]).returncode: print(f"{row['name']}: install failed"); failed += 1
    return failed
