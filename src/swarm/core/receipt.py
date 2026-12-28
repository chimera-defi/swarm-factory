"""One job attempt's durable structured result, written atomically beside its log."""
import json, os, tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
TOKEN_FIELDS = ("fresh", "cached", "output", "reasoning")
@dataclass
class Receipt:
    task: str
    attempt: int = 0
    lane: str = ""
    provider: str = ""
    model_asked: str = ""
    model_used: str = ""
    where: str = ""
    box_id: str = ""
    queued: float | None = None
    start: float | None = None
    end: float | None = None
    rc: int | None = None
    result: str = ""
    cause: str = ""
    tokens: dict = field(default_factory=lambda: dict.fromkeys(TOKEN_FIELDS))
    cost_usd: float | None = None
    cost_source: str = ""
    base_sha: str = ""
    head_sha: str = ""
    git_repo: str = ""
    files_changed: list = field(default_factory=list)
    verdict: str = ""
    mem_kb: int | None = None
    cpu_s: float | None = None
    frame: str = ""
    templates: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    preflight: dict = field(default_factory=dict)
def receipt_path(out_dir, job_id) -> Path:
    return Path(out_dir) / f"{job_id}.json"
def write_receipt(path, receipt) -> Path:
    """Write receipt as formatted JSON, atomically (a temp file in the same dir, then replace)."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(receipt), indent=2, sort_keys=True) + "\n"); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
    return path
