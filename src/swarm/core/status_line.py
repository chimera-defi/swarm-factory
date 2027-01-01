"""Status ledger row format: timestamp shapes, the Row record and line parsing."""
from __future__ import annotations

import calendar
import pathlib
import re
from dataclasses import dataclass, field

OLD_TS = re.compile(r"^(\d{1,2}):(\d{2})Z$")
ISO_TS = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?Z?$")
PREFIX_TS = re.compile(r"^(\d{2})-(\d{2}) (\d{2}):(\d{2})Z$")
EPOCH_TS = re.compile(r"^\d{9,}(?:\.\d+)?$")


@dataclass
class Row:
    """One status ledger line, columns named; `raw` keeps the original text."""
    ts: str = ""
    job_id: str = ""
    lane: str = ""
    status: str = ""
    detail: str = ""
    raw: str = ""
    cells: list[str] = field(default_factory=list)


def _is_clock(cell):
    """True for any of the ledger's timestamp shapes (used for the leading cell)."""
    if not cell[:1].isdigit(): return False
    rx = OLD_TS if len(cell) <= 8 and cell.endswith("Z") and ":" in cell else PREFIX_TS if len(cell) == 12 and cell[2:3] == "-" and cell[11:] == "Z" else ISO_TS if len(cell) > 15 and cell[4:5] == "-" else EPOCH_TS
    return bool(rx.match(cell))


def _is_stamp(cell):
    """True only for an exact trailing stamp: a full ISO stamp or an epoch."""
    return bool((ISO_TS if len(cell) > 15 and cell[4:5] == "-" and cell[10:11] in ("T", " ") else EPOCH_TS).match(cell)) if cell[:1].isdigit() else False


def epoch(text) -> float | None:
    """Epoch seconds for an ISO stamp or epoch number, else None."""
    if isinstance(text, (int, float)):
        return float(text)
    t = (text or "").strip()
    if EPOCH_TS.match(t):
        try: return float(t)
        except ValueError: return None
    m = ISO_TS.match(t)
    if not m: return None
    y, mo, d, h, mi = (int(m.group(i)) for i in range(1, 6))
    try: return float(calendar.timegm((y, mo, d, h, mi, int(m.group(6) or 0))))
    except (ValueError, OverflowError): return None


def parse_line(line: str) -> Row | None:
    """Parse one status ledger line; None for blank or torn rows."""
    if line is None: return None
    raw = line.rstrip("\n")
    if not raw.strip(): return None
    cells, ts = raw.split("\t"), ""
    for i in range(len(cells) - 1, 0, -1):
        if _is_stamp(cells[i]): ts = cells.pop(i); break
    if cells and _is_clock(cells[0]):
        if not ts: ts = cells[0]
        del cells[0]
    elif ts: del cells[0]
    elif cells: ts = cells[0]; del cells[0]
    if len(cells) < 3: return None
    lane, job_id, status = cells[:3]
    return Row(ts=ts, job_id=job_id, lane=lane, status=status, detail="\t".join(cells[3:]),
               raw=raw, cells=[ts, lane, job_id, status, *cells[3:]])


def status_file(root):
    """Path of a state root's status ledger (callers get the filename from here)."""
    return pathlib.Path(root) / "STATUS.tsv"
