"""Post-job checks and prompt template versions: small files beside this one are the checks."""
import importlib.util, pathlib, re

from swarm.core import config as _config

HERE = pathlib.Path(__file__).resolve().parent
CHAIN = re.compile(r"(-cont|-retry|-rq)+$")


def load_checks(directory=None):
    """Every check file in the directory (one module per *.py except __init__); import failures are recorded, never raised."""
    out = []
    for p in sorted(pathlib.Path(directory or HERE).glob("*.py")):
        if p.name == "__init__.py":
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"_swarm_hook_{p.stem}", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            out.append({"name": getattr(mod, "NAME", p.stem), "measure": getattr(mod, "MEASURE", ""),
                        "kinds": tuple(getattr(mod, "KINDS", ())), "check": mod.check})
        except Exception as e:
            out.append({"name": p.stem, "measure": "", "kinds": (), "error": f"{type(e).__name__}: {e}"})
    return out


def list_checks(directory=None):
    """(NAME, MEASURE) of every check file, for `swarm stats`; a broken file still names its error."""
    return [{"name": c["name"], "measure": c["measure"]} for c in load_checks(directory)]


def run(job_id, kind, diff, final_text, brief="", checks=None):
    """Run every check matching kind; {NAME: {status, finding|error}}. A raising check is an error, never a job failure."""
    out, base = {}, CHAIN.sub("", str(job_id or ""))
    for c in load_checks() if checks is None else checks:
        name, kinds = c["name"], c.get("kinds") or ()
        if c.get("error"):
            out[name] = {"status": "error", "error": c["error"][:200]}
            continue
        if kinds and kind and kind not in kinds:
            continue
        if name == "empty_done" and (_config.noop_expected(base) or _config.report_only(base, brief) or _config.report_only(base, final_text)):
            continue
        try:
            finding = c["check"](diff or "", final_text or "")
            out[name] = {"status": "flagged" if finding else "clean", "finding": str(finding)[:240] if finding else ""}
        except Exception as e:
            out[name] = {"status": "error", "error": f"{type(e).__name__}: {e}"[:200]}
    return out
