"""Opt-in in-worker pre-flight verification: fast deterministic checks of a worktree diff before a job ends.

Standalone module: nothing in worker.py/execute.py calls it yet. It reads the brief, the diff from base_sha to the
worktree, and reuses landing.leaks and core.privacy for every secret/private-value pattern (no regexes repeated here).
"""
from __future__ import annotations

import fnmatch
import io
import pathlib
import re
import subprocess
import time
from dataclasses import dataclass, field

from swarm.core import brief as _brief
from swarm.core import config as _config
from swarm.core import privacy
from swarm.core.landing import leaks


_MAX_FILE_CHARS = 1 << 20
_MAX_UNTRACKED_CHARS = 2 << 20
_MAX_UNTRACKED_LINES = 5000
_MAX_SYNTAX_BYTES = 1 << 20


@dataclass(frozen=True)
class PreflightFinding:
    """One failed pre-flight check; messages never repeat a matched secret value."""
    check: str
    message: str
    severity: str = "error"
    path: str = ""
    line: int = 0


@dataclass
class PreflightResult:
    """Structured result of run_preflight: ok is true when no error-severity finding was raised."""
    ok: bool
    findings: list[PreflightFinding] = field(default_factory=list)
    checks_run: list[str] = field(default_factory=list)
    elapsed_s: float = 0.0


def preflight_enabled(conf=None):
    """True only when verify.preflight is explicitly true (default False); read here, never wired live yet."""
    if conf is None:
        try:
            conf = _config.load()
        except (Exception, SystemExit):
            return False
    return bool(((conf or {}).get("verify") or {}).get("preflight", False) is True)


def _git(wt, args, timeout):
    try:
        done = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 124, ""
    return done.returncode, done.stdout


def _changed(wt, base_sha, timeout):
    """({path: status} for the diff from base_sha to the worktree plus untracked files, commit count)."""
    rc, out = _git(wt, ["diff", "--name-status", "--no-renames", "-z", str(base_sha)], timeout)
    changes = {}
    if rc == 0:
        tokens = out.split("\0")
        for i in range(0, len(tokens) - 1, 2):
            status, path = tokens[i].strip(), tokens[i + 1]
            if status and path:
                changes[path] = status[:1]
    rc_u, out_u = _git(wt, ["ls-files", "--others", "--exclude-standard", "-z"], timeout)
    if rc_u == 0:
        for path in out_u.split("\0"):
            if path and path not in changes:
                changes[path] = "A"
    rc_c, out_c = _git(wt, ["rev-list", "--count", f"{base_sha}..HEAD"], timeout)
    try:
        commits = int(out_c.strip()) if rc_c == 0 else 0
    except ValueError:
        commits = 0
    return changes, commits


def _declared_paths(brief_text):
    headers = _brief.parse(brief_text or "").headers
    raw = headers.get("paths", "")
    if not raw:
        m = re.search(r"(?mi)^\s*paths:[ \t]*(.+)$", brief_text or "")
        raw = m[1].strip() if m else ""
    return [x for x in re.split(r"[,\s]+", raw.strip()) if x]


def _in_scope(path, declared):
    p = path[2:] if path.startswith("./") else path
    for entry in declared:
        e = entry[2:] if entry.startswith("./") else entry
        if e.endswith("/") and p.startswith(e):
            return True
        if re.search(r"[*?[]", e):
            if fnmatch.fnmatchcase(p, e):
                return True
        elif p == e or p.startswith(e + "/"):
            return True
    return False


def _requested(path, brief_text):
    text = brief_text or ""
    allowed = _brief.allowed_text(text)
    name = pathlib.PurePosixPath(path).name
    writes = _brief.body_write_files(text)
    if path in writes or any(pathlib.PurePosixPath(x).name == name for x in writes):
        return True
    if path in allowed or name in allowed:
        return True
    return path.startswith("priv_reports/") and "priv_reports" in allowed


def _is_stray(path, brief_text):
    if _requested(path, brief_text):
        return False
    if path.startswith("priv_reports/"):
        return True
    if "/" not in path and (fnmatch.fnmatchcase(path, "fx-*.md") or fnmatch.fnmatchcase(path, "REVIEW_*.md")):
        return True
    return False


def _untracked_lines(wt, timeout):
    root = pathlib.Path(wt)
    rc, out = _git(wt, ["ls-files", "--others", "--exclude-standard", "-z"], timeout)
    if rc != 0:
        return []
    lines, chars = [], 0
    deadline = time.monotonic() + max(0.1, float(timeout or 0))
    for path in out.split("\0"):
        if not path:
            continue
        if time.monotonic() >= deadline or chars >= _MAX_UNTRACKED_CHARS or len(lines) >= _MAX_UNTRACKED_LINES:
            break
        p = root / path
        try:
            if not p.is_file():
                continue
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                text = fh.read(min(_MAX_FILE_CHARS, _MAX_UNTRACKED_CHARS - chars))
        except (OSError, ValueError):
            continue
        chars += len(text)
        lines.append((path, 0, path))
        for n, line in enumerate(io.StringIO(text), 1):
            if n > _MAX_UNTRACKED_LINES or len(lines) >= _MAX_UNTRACKED_LINES or time.monotonic() >= deadline:
                break
            if line.endswith("\n"):
                line = line[:-1]
            if line.endswith("\r"):
                line = line[:-1]
            lines.append((path, n, line.replace("\0", "")))
    return lines


def _secret_findings(wt, base_sha, timeout):
    out, seen = [], set()
    started = time.monotonic()
    lines = list(leaks.worktree_lines(str(wt), str(base_sha), timeout=timeout))
    lines += _untracked_lines(wt, max(0.1, timeout - (time.monotonic() - started)))
    for hit in leaks.found_in_lines(lines):
        msg = f"secret/private value: {hit}"
        if msg not in seen:
            seen.add(msg)
            local = hit.rsplit(" in ", 1)[-1]
            path, line = local, 0
            if ":" in local and local.rsplit(":", 1)[-1].isdigit():
                path, num = local.rsplit(":", 1)
                line = int(num)
            out.append(PreflightFinding("secrets", msg, path=path, line=line))
    for path, n, text in lines:
        if not n:
            continue
        hits = privacy.privacy_unsafe(text)
        if hits:
            marker = hits[0][1]
            msg = f"{marker} in {path}:{n}"
            if msg not in seen:
                seen.add(msg)
                out.append(PreflightFinding("secrets", f"secret/private value: {msg}", path=path, line=n))
    return out


def _syntax_findings(wt, changes, timeout):
    out = []
    root = pathlib.Path(wt)
    deadline = time.monotonic() + max(0.1, float(timeout or 0))
    for path, status in sorted(changes.items()):
        if status == "D" or time.monotonic() >= deadline:
            continue
        p = root / path
        try:
            if not p.is_file() or p.stat().st_size > _MAX_SYNTAX_BYTES:
                continue
        except (OSError, ValueError):
            continue
        if path.endswith(".py"):
            try:
                source = p.read_text(encoding="utf-8", errors="replace")
                compile(source, path, "exec")
            except SyntaxError as e:
                out.append(PreflightFinding("syntax", f"python syntax error: {e.msg} (line {e.lineno})", path=path, line=e.lineno or 0))
            except (OSError, ValueError, RecursionError, MemoryError) as e:
                out.append(PreflightFinding("syntax", f"python syntax error: {type(e).__name__}", path=path))
        elif path.endswith(".sh"):
            try:
                done = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True, timeout=max(0.1, deadline - time.monotonic()))
            except (OSError, subprocess.TimeoutExpired) as e:
                out.append(PreflightFinding("syntax", f"bash syntax check unavailable: {type(e).__name__}", path=path))
                continue
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "bash -n failed").strip().splitlines()[-1]
                out.append(PreflightFinding("syntax", f"shell syntax error: {detail}", path=path))
    return out


def _filesystem_strays(wt):
    root = pathlib.Path(wt)
    out = []
    priv = root / "priv_reports"
    try:
        if priv.is_dir():
            for p in sorted(priv.rglob("*")):
                try:
                    if p.is_file():
                        out.append(p.relative_to(root).as_posix())
                except (OSError, ValueError):
                    continue
        for pattern in ("fx-*.md", "REVIEW_*.md"):
            for p in sorted(root.glob(pattern)):
                try:
                    if p.is_file():
                        out.append(p.name)
                except (OSError, ValueError):
                    continue
    except (OSError, ValueError):
        pass
    return out


def run_preflight(wt, base_sha, brief_text, *, noop_expected=False, timeout_s=30):
    """Run the fast deterministic pre-flight checks on wt against base_sha; never raises on check failures."""
    started = time.monotonic()
    findings, checks = [], []
    budget = max(1.0, float(timeout_s or 0))

    def left():
        return max(0.1, budget - (time.monotonic() - started))

    checks.append("noop")
    changes, commits = _changed(wt, base_sha, left())
    if not changes and commits == 0 and not noop_expected:
        findings.append(PreflightFinding("noop", "unexpected noop: zero commits and no changes against base"))

    checks.append("syntax")
    findings.extend(_syntax_findings(wt, changes, left()))

    checks.append("secrets")
    findings.extend(_secret_findings(wt, base_sha, left()))

    checks.append("stray_reports")
    for path, status in sorted(changes.items()):
        if status != "D" and _is_stray(path, brief_text):
            findings.append(PreflightFinding("stray_reports", f"unrequested private report artifact: {path}", path=path))
    for path in _filesystem_strays(wt):
        if path in changes or not _is_stray(path, brief_text):
            continue
        if _git(wt, ["cat-file", "-e", f"{base_sha}:{path}"], left())[0] == 0:
            continue
        findings.append(PreflightFinding("stray_reports", f"unrequested private report artifact: {path}", path=path))

    checks.append("paths")
    declared = _declared_paths(brief_text)
    if declared:
        for path in sorted(changes):
            if not _in_scope(path, declared):
                findings.append(PreflightFinding("paths", f"path outside declared paths: {path}", path=path))

    ok = not any(f.severity == "error" for f in findings)
    return PreflightResult(ok=ok, findings=findings, checks_run=checks, elapsed_s=time.monotonic() - started)


def format_repair_prompt(result):
    """Short repair instruction for an in-session fix pass; empty string when the result is ok."""
    if result.ok:
        return ""
    lines = [f"Pre-flight verification failed with {len(result.findings)} finding(s):"]
    for f in result.findings:
        lines.append(f"- {f.check}: {f.message}")
    lines.append("Repair these issues, stay inside the brief's scope, and re-run the checks.")
    return "\n".join(lines)
