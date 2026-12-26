"""Pick the test command for a branch: the configured one, else the changed tests, else syntax checks."""
import os, pathlib, re, shlex, shutil

from swarm.core.landing.resolve import _git

def _uv_pytest(wt):   # pytest under uv, the cwd on sys.path; --frozen needs a lockfile, --isolated resolves without writing one
    unlocked = (pathlib.Path(wt) / "pyproject.toml").is_file() and not (pathlib.Path(wt) / "uv.lock").is_file()
    return f"uv run {'--isolated' if unlocked else '--frozen'} --with pytest python -m pytest"

def _bare_path(v, wt=None):
    """A string holding a path separator or file name with no command words is a path, not a test command (an executable script in the worktree still is one)."""
    s = (v or "").strip()
    if not (s and not any(c.isspace() for c in s) and ("/" in s or "\\" in s or re.search(r"\.[A-Za-z][A-Za-z0-9]{0,5}$", s))): return False
    try: return not (wt and (p := pathlib.Path(wt) / s).is_file() and os.access(p, os.X_OK))
    except OSError: return True


def _tests_for(repo, wt, main, train, tests, name):
    if not isinstance(tests, dict): tests = {}   # a bare path/command (or any non-map) is not a repo -> test command table
    for k in (name, str(repo), os.path.realpath(str(repo))):
        v = tests.get(k)
        if isinstance(v, str) and v.strip() and not _bare_path(v, wt): return v
    changed = [f for f in _git(wt, "diff", "--name-only", f"{main}..{train}").splitlines() if f]
    picks = []
    for f in changed:
        p = pathlib.Path(f); b = p.name
        if b.endswith(".py") and (b.startswith("test_") or b.endswith("_test.py")): picks.append(f)
        elif b.endswith(".py"):
            for base in (p.parent, pathlib.Path("."), pathlib.Path("tests"), pathlib.Path("tests/unit")):
                for tp in (base / f"test_{p.stem}.py", base / f"{p.stem}_test.py"):
                    if (wt / tp).is_file(): picks.append(str(tp))
    picks = list(dict.fromkeys(p for p in picks if (wt / p).is_file()))
    if picks:
        return (_uv_pytest(wt) if shutil.which("uv") else "python3 -m pytest") + " -q " + " ".join(shlex.quote(p) for p in picks)
    cmds = []
    for f in changed:
        if not (wt / f).is_file(): continue
        q = shlex.quote(f)
        if f.endswith(".py"): cmds.append(f"python3 -m py_compile {q}")
        elif f.endswith(".sh"): cmds.append(f"bash -n {q}")
        elif f.endswith((".js", ".mjs", ".cjs")): cmds.append(f"node --check {q}")
    cmds.append(f"git diff --check {shlex.quote(main)}..{shlex.quote(train)}")
    return " && ".join(cmds)
