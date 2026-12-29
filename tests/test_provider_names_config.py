"""Provider and lane names are configuration, not new special cases in core code."""
import ast
import pathlib
import re

TOP = pathlib.Path(__file__).resolve().parents[1]
RULE = "Lanes, models, caps, bounds and schedule are config, not code"

PROVIDER_NAMES = (
    "primeintellect", "commandcode", "godeepseek", "primepaid", "devinhaiku", "devinsonnet",
    "apihaiku", "apisonnet", "apiopus", "nemolite", "nemosuper", "museember", "bigpickle",
    "mimofree", "savantgo", "opendesign", "anthropic", "deepseek", "fireworks", "flyrouter",
    "openai", "savant", "stencil", "vercel", "devin", "prime", "antseed", "flint", "iceman",
)
PROVIDER_RX = {name: re.compile(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])") for name in PROVIDER_NAMES}

# Today's legitimate or inherited occurrences. A removal is always fine; one more occurrence fails.
ALLOWED_OCCURRENCES = {
    ("src/swarm/addons/export_guard.py", "anthropic"): 1,
    ("src/swarm/addons/export_guard.py", "deepseek"): 1,
    ("src/swarm/addons/export_guard.py", "devin"): 1,
    ("src/swarm/addons/feed.py", "prime"): 1,
    ("src/swarm/addons/operator.py", "prime"): 6,
    ("src/swarm/addons/reports.py", "anthropic"): 1,
    ("src/swarm/boxes/devin.py", "devin"): 5,
    ("src/swarm/boxes/job.py", "devin"): 6,
    ("src/swarm/boxes/offload.py", "devin"): 8,
    ("src/swarm/boxes/providers/devin.py", "devin"): 6,
    ("src/swarm/cli.py", "devin"): 4,
    ("src/swarm/cli.py", "flyrouter"): 2,
    ("src/swarm/commands/__init__.py", "fireworks"): 2,
    ("src/swarm/commands/__init__.py", "flyrouter"): 6,
    ("src/swarm/core/allocator.py", "devin"): 1,
    ("src/swarm/core/claim.py", "devin"): 1,
    ("src/swarm/core/clean.py", "devin"): 1,
    ("src/swarm/core/gates.py", "devin"): 1,
    ("src/swarm/core/pools.py", "anthropic"): 2,
    ("src/swarm/core/pools.py", "commandcode"): 1,
    ("src/swarm/core/pools.py", "devin"): 2,
    ("src/swarm/core/pools.py", "openai"): 2,
    ("src/swarm/core/pools.py", "vercel"): 4,
    ("src/swarm/core/privacy.py", "openai"): 1,
    ("src/swarm/core/prompt.py", "deepseek"): 15,
    ("src/swarm/core/quota.py", "fireworks"): 1,
    ("src/swarm/core/settings.py", "anthropic"): 2,
    ("src/swarm/core/settings.py", "commandcode"): 4,
    ("src/swarm/core/settings.py", "deepseek"): 12,
    ("src/swarm/core/settings.py", "devin"): 6,
    ("src/swarm/core/settings.py", "fireworks"): 1,
    ("src/swarm/core/settings.py", "openai"): 1,
    ("src/swarm/core/settings.py", "opendesign"): 1,
    ("src/swarm/core/settings.py", "prime"): 6,
    ("src/swarm/core/settings.py", "primeintellect"): 2,
    ("src/swarm/core/settings.py", "savant"): 3,
    ("src/swarm/core/settings.py", "stencil"): 3,
    ("src/swarm/core/settings.py", "vercel"): 6,
    ("src/swarm/core/telemetry.py", "devin"): 1,
    ("src/swarm/core/telemetry.py", "fireworks"): 4,
    ("src/swarm/core/telemetry_boxes.py", "devin"): 3,
    ("src/swarm/core/telemetry_ingest.py", "devin"): 2,
    ("src/swarm/core/telemetry_ingest.py", "vercel"): 2,
    ("src/swarm/core/telemetry_parse.py", "devin"): 25,
    ("src/swarm/core/telemetry_schema.py", "devin"): 2,
    ("src/swarm/core/telemetry_schema.py", "fireworks"): 1,
    ("src/swarm/core/worker.py", "devin"): 4,
    ("src/swarm/addons/operator.py", "go"): 8,
    ("src/swarm/addons/pulse.py", "go"): 1,
    ("src/swarm/addons/scorecard.py", "go"): 16,
    ("src/swarm/boxes/agent37.py", "go"): 1,
    ("src/swarm/boxes/group.py", "go"): 1,
    ("src/swarm/boxes/offload.py", "go"): 3,
    ("src/swarm/boxes/ssh.py", "go"): 3,
    ("src/swarm/cli.py", "go"): 4,
    ("src/swarm/core/claim.py", "go"): 6,
    ("src/swarm/core/config.py", "go"): 1,
    ("src/swarm/core/gates.py", "go"): 1,
    ("src/swarm/core/groom.py", "go"): 2,
    ("src/swarm/core/landing/branch.py", "go"): 4,
    ("src/swarm/core/landing/ready.py", "go"): 2,
    ("src/swarm/core/pools.py", "go"): 29,
    ("src/swarm/core/prompt.py", "go"): 1,
    ("src/swarm/core/quota.py", "go"): 10,
    ("src/swarm/core/requeue.py", "go"): 1,
    ("src/swarm/core/runner.py", "go"): 4,
    ("src/swarm/core/settings.py", "go"): 14,
    ("src/swarm/core/supply.py", "go"): 1,
    ("src/swarm/core/telemetry.py", "go"): 4,
    ("src/swarm/core/telemetry_ingest.py", "go"): 2,
    ("src/swarm/core/worker.py", "go"): 6,
}


def _docstrings(tree):
    out = set()
    for node in ast.walk(tree):
        if (isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.body and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str)):
            out.add(id(node.body[0].value))
    return out


def _go_provider_occurrences(path):
    rx = re.compile(r"(?<![a-z0-9])go(?![a-z0-9])")
    tree = ast.parse(path.read_text())
    docstrings = _docstrings(tree)
    count = 0
    for node in ast.walk(tree):
        values = []
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                and not any(ch.isspace() for ch in node.value)):
            values.append(node.value)
        elif isinstance(node, ast.Name):
            values.append(node.id)
        elif isinstance(node, ast.arg):
            values.append(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            values.append(node.name)
        elif isinstance(node, ast.Attribute):
            values.append(node.attr)
        count += sum(len(rx.findall(value.lower())) for value in values)
    return count


def test_provider_names_stay_in_routing_config_and_adapters():
    """REQUIREMENTS.md says: "Lanes, models, caps, bounds and schedule are config, not code"."""
    requirements = TOP / "REQUIREMENTS.md"
    if requirements.is_file():   # the public export does not publish it; the scan below still runs there
        assert RULE in requirements.read_text()
    extra = []
    for path in sorted((TOP / "src" / "swarm").rglob("*.py")):
        rel = path.relative_to(TOP).as_posix()
        if "adapters" in path.parts:
            continue
        text = path.read_text().lower()
        counts = {name: len(rx.findall(text)) for name, rx in PROVIDER_RX.items()}
        counts["go"] = _go_provider_occurrences(path)
        for name, count in counts.items():
            allowed = ALLOWED_OCCURRENCES.get((rel, name), 0)
            if count > allowed:
                extra.append(f"{rel}: {count} occurrences of {name!r} (allowlist has {allowed})")
    assert not extra, "new provider/lane name outside routing config or adapters:\n" + "\n".join(extra)
