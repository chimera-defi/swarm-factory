"""Documentation parity: links resolve, named commands exist, module rows match the code, and the settings table is exact."""
import ast
import pathlib
import re

from swarm.core import settings

TOP = pathlib.Path(__file__).resolve().parents[1]
DOCS = [TOP / "README.md", TOP / "CONTRIBUTING.md", TOP / "skills/swarm/SKILL.md",
        *sorted((TOP / "docs").glob("*.md")), *sorted((TOP / "examples").glob("*/README.md"))]


def _markdown_links(text):
    for m in re.finditer(r"!?\[[^\]]*\]\(([^)]+)\)", text):
        target = m.group(1).split()[0].strip("<>")
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        yield target


def test_documentation_links_resolve():
    broken = []
    for path in DOCS:
        for target in _markdown_links(path.read_text()):
            dest = target.split("#", 1)[0]
            if dest and not (path.parent / dest).exists():
                broken.append(f"{path.relative_to(TOP)} -> {target}")
    assert not broken, broken


def _registry_names():
    tree = ast.parse((TOP / "src/swarm/commands/__init__.py").read_text())
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_SPECS" for t in node.targets):
            for item in node.value.elts:
                row_names = item.elts[0].value
                names.update(row_names.split())
    names.add("hamster")
    return names


def _commands_named(text):
    pieces = re.findall(r"```[^\n]*\n(.*?)```", text, re.S) + re.findall(r"`([^`\n]+)`", text)
    out = set()
    for piece in pieces:
        out.update(re.findall(r"(?<![\w-])(?:current/|\./|~/)?swarm[ \t]+([a-z][a-z0-9-]*)", piece))
    return out


def test_documented_commands_exist_in_the_registry():
    known = _registry_names()
    bad = {}
    for path in (TOP / "README.md", TOP / "skills/swarm/SKILL.md", TOP / "docs/REFERENCE.md"):
        missing = _commands_named(path.read_text()) - known
        if missing:
            bad[str(path.relative_to(TOP))] = sorted(missing)
    assert not bad, bad


def _doc_modules():
    rows = {}
    for line in (TOP / "docs/ARCHITECTURE.md").read_text().splitlines():
        cells = [x.strip() for x in line.strip("|").split("|")]
        if len(cells) == 4 and re.fullmatch(r"(core|adapters|lanes|boxes|addons|hooks|commands|swarm)/[\w/]+\.py|(cli|app|fill|ops_loop)\.py", cells[0]):
            rows[cells[0]] = cells[0]
    return rows


def _code_modules():
    pkg = TOP / "src/swarm"
    out = set()
    for f in pkg.rglob("*.py"):
        rel = f.relative_to(pkg).as_posix()
        if rel.endswith("/__init__.py"):
            out.add(rel)
        elif rel == "__init__.py":
            out.add("swarm/__init__.py")
        elif "/" not in rel:
            out.add(rel)
        else:
            out.add(rel)
    return out


def test_architecture_rows_match_module_files():
    rows = set(_doc_modules())
    code = _code_modules()
    assert rows == code, {"missing_rows": sorted(code - rows), "extra_rows": sorted(rows - code)}


def test_reference_settings_table_is_exact():
    page = (TOP / "docs/REFERENCE.md").read_text()
    start = page.index("| Key | Default | Meaning |")
    end = page.index("\n\n", start)
    assert page[start:end] == settings.reference()
