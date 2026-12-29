"""One canonical failure-cause classifier for lanes, telemetry and reports."""
from __future__ import annotations

import re

# Error wording absorbed from the runner and telemetry.
QUOTA = re.compile(
    r"(?:http|status|status code|error)\W{0,8}(?:402|403|429)\b|"
    r"freeusagelimit|gousagelimit|hit your usage limit|usage limit (?:has been )?(?:reached|exceeded)|"
    r"reached (?:your )?(?:[\w-]+ ){0,3}usage limit|usage limit for your plan|"
    r"quota exceeded|quota has been exhausted|out_of_quota|out of quota|"
    r"billing[_ -]?restricted|balance (?:is )?(?:empty|exhausted)|balance exhausted|"
    r"credit balance is too low|out of credits|insufficient[ _](?:credit|balance|funds)|"
    r"insufficient (?:credit|balance|funds)|credit[_ -]?depleted|"
    r"quota[_ ]?(?:has been |is )?(?:exceeded|exhausted|reached)|"
    r"resource_exhausted|exceeded (?:your |the )?(?:current )?quota|refused: subq spend",
    re.I,
)
PROVIDER_ERR = re.compile(
    r"\b(?:429|5\d\d)\b|overloaded|timeout|connection reset|econn|endpoint is unavailable|"
    r"model_call_unavailable|model_reply_empty|unexpected server error|internal server error|"
    r"upstream request failed|bad gateway|service unavailable|api error|\bunavailable\b",
    re.I,
)
RATE_LIMIT = re.compile(
    r"(?<![0-9a-z])429(?![0-9a-z])|too many requests|too many concurrent|"
    r"rate[ _-]?limit(?:ed|ing|er)?|free[ _-]?usage[ _-]?limit|gousagelimit|"
    r"model allowance|used its model allowance",
    re.I,
)
AUTH = re.compile(r"\b401\b|unauthori[sz]ed|invalid api key|authentication (?:failed|error)", re.I)
FORBIDDEN = re.compile(r"\b403\b|forbidden", re.I)
TIMEOUT = re.compile(r"\brc=124\b|\btime[ -]?out\b|\btimed out\b|deadline exceeded|request timeout|gateway timeout", re.I)
STALL = re.compile(r"\bstall(?:ed|ing)?\b|no progress|silent[- ]for", re.I)
NO_CHANGE = re.compile(r"\bno[ _-]?change\b|\bnoop\b|\bno[ _-]?work\b", re.I)
CHECK_FAILED = re.compile(r"\bcheck[_ -]?failed\b|\bcheck failed\b", re.I)
STALE_OUTPUT = re.compile(r"\bstale[_ -]?output\b|\bstale output\b", re.I)
NO_RECEIPT = re.compile(r"\bno[_ -]?receipt\b|\bno receipt\b", re.I)
MISSING_OUTPUT = re.compile(r"\bmissing[_ -]?output\b|\bmissing output\b", re.I)
BOX_ERROR = re.compile(
    r"\bbox[_ -]?(?:error|failed)\b|\bsandbox[_ -]?(?:error|failed)\b|\bsandbox failed\b",
    re.I,
)
KEY_IN_DIFF = re.compile(r"key[-_ ]?in[-_ ]?diff|leaked key|secret.{0,12}diff", re.I)
OUTAGE = re.compile(r"\bprovider[_ -]?outage\b|\boutage\b", re.I)
MODEL_UNAVAILABLE = re.compile(
    r"model_call_unavailable|model_reply_empty|model did not answer|"
    r"ended its turn without a response|endpoint is unavailable",
    re.I,
)
TOOL_ERROR = re.compile(
    r"rc=(?:2|127)\b|command not found|no such file|errno 2|not a git|no-repo|"
    r"jsondecode|json decode|invalid json|expecting value|pathspec|"
    r"already checked out|worktree add failed|cannot lock|lock timeout|lock held",
    re.I,
)
OOM_TEXT = re.compile(
    r"out of memory|cannot allocate memory|memoryerror|\boom[-_ ]?kill(?:er|ed)?\b|"
    r"\boom\b[^\n]{0,30}(?:kill|killed|killer|exit|signal|memory|cap)\b|"
    r"\b(?:kill|killed|exit|signal|memory|cap)\b[^\n]{0,30}\boom\b|"
    r"killed at the [^\n]{0,40}memory cap",
    re.I,
)
OOM = re.compile(
    OOM_TEXT.pattern + r"|rc=-9\b|rc=137\b|agent exited \(signal:\s*9\s*\(sigkill\)\)",
    re.I,
)
OPERATOR_STOP = re.compile(
    r"\bcancelled: (?:operator|user|by hand)\b|\bcanceled: (?:operator|user|by hand)\b|"
    r"\bcancelled by (?:the )?(?:operator|user|hand)\b|\bcanceled by (?:the )?(?:operator|user|hand)\b|"
    r"\bstopped by (?:the )?(?:operator|user|hand)\b|"
    r"\boperator (?:stop|cancel|kill)\b|\bcancel requested\b",
    re.I,
)
REBOOT = re.compile(r"\breboot(?:ed|ing)?\b|\bbox (?:was )?(?:lost|reset|restarted)\b", re.I)
PREFLIGHT = re.compile(r"\bpreflight:([a-z0-9_]+)\b", re.I)


def classify_error(text, rc=0) -> str:
    """Return one stable cause token for error text, outcome text and exit code."""
    t = str(text or "").lower()
    try: rc_int = int(rc or 0)
    except (TypeError, ValueError): rc_int = 0
    if m := PREFLIGHT.search(str(text or "")): return "preflight:" + m[1].lower()

    for rx, cause in (
        (NO_RECEIPT, "no_receipt"), (STALE_OUTPUT, "stale_output"), (MISSING_OUTPUT, "missing_output"),
        (CHECK_FAILED, "check_failed"), (BOX_ERROR, "box_error"), (STALL, "stall"), (NO_CHANGE, "no_change"),
        (KEY_IN_DIFF, "key_in_diff"), (RATE_LIMIT, "rate_limit_429"), (AUTH, "auth_401"),
        (FORBIDDEN, "forbidden_403"), (QUOTA, "quota"), (OPERATOR_STOP, "cancelled"), (REBOOT, "box_error"),
    ):
        if rx.search(t):
            return cause
    if TIMEOUT.search(t) or rc_int == 124: return "timeout"
    if OUTAGE.search(t): return "provider_outage"
    if MODEL_UNAVAILABLE.search(t): return "model_unavailable"
    if PROVIDER_ERR.search(t): return "provider_error"
    if TOOL_ERROR.search(t): return "tool_error"
    if OOM.search(t) or rc_int in (-9, 137): return "oom"
    if rc_int in (-15, 143): return "killed_sigterm"   # SIGTERM (or shell 128+15) is a stop kill, never a lane crash
    return "other"

