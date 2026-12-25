"""Canonical failure/kind classifier and the lane adapter protocol."""
import pathlib
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SRC = REPO / "src"
for p in (str(SRC), str(REPO)):
    if p not in sys.path:
        sys.path.insert(0, p)

from swarm.core import causes as C


ERROR_CASES = [
    ("fail no_receipt", 1, "no_receipt"),
    ("fail stale_output", 1, "stale_output"),
    ("fail missing_output", 1, "missing_output"),
    ("fail check_failed", 1, "check_failed"),
    ("sandbox failed: patch apply error", 1, "box_error"),
    ("stalled-5min-no-output", 124, "stall"),
    ("ok no-change", 0, "no_change"),
    ("leaked key in diff", 1, "key_in_diff"),
    ("Error: HTTP 429 Too Many Requests", 1, "rate_limit_429"),
    ("FreeUsageLimitError", 1, "rate_limit_429"),
    ("HTTP 401 invalid api key", 1, "auth_401"),
    ("HTTP 403 Forbidden", 1, "forbidden_403"),
    ("Error: HTTP 402 insufficient credit", 1, "quota"),
    ("out of credits", 1, "quota"),
    ("quota exceeded", 1, "quota"),
    ("request timeout", 1, "timeout"),
    ("", 124, "timeout"),
    ("provider outage", 1, "provider_outage"),
    ("model_call_unavailable", 1, "model_unavailable"),
    ("Error: HTTP 500 Internal Server Error", 1, "provider_error"),
    ("Error: HTTP 503 Service Unavailable", 1, "provider_error"),
    ("no such file or directory", 1, "tool_error"),
    ("Out of memory", 1, "oom"),
    ("", -9, "oom"),
    ("", 0, "other"),
]

@pytest.mark.parametrize("text,rc,cause", ERROR_CASES)
def test_classify_error(text, rc, cause):
    assert C.classify_error(text, rc=rc) == cause
    assert C.classify_error(text, rc) == cause
