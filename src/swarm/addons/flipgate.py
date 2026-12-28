#!/usr/bin/env python3
"""Keep or drop an edit on paired outcomes, not on the mean (CLS-RSI, arXiv 2612.35114, section 3).

  python -m swarm.addons.flipgate wake FILE            probes: recent failures plus sampled recent successes
  python -m swarm.addons.flipgate sleep FILE --rho R    held-out tasks, before a rule goes always-on
  python -m swarm.addons.flipgate rho   FILE            R from an A/A run: how often an unchanged setup disagrees with itself

FILE is JSON lines, one paired task per line: {"id": "t1", "old": 0, "new": 1}. old/new are pass 1 / fail 0 of the
current and the edited setup. Optional: "applied": false (the edit never touched this task, so wake gives no credit),
"source": "name" (sleep checks each source on its own). Exit 0 keep, 1 drop, 2 bad input."""
import argparse, json, math, sys


def read(path):
    rows = []
    with open(path) as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            if not isinstance(r, dict) or "id" not in r or r.get("old") not in (0, 1) or r.get("new") not in (0, 1):
                raise ValueError(f"line {n}: needs id, old 0/1, new 0/1")
            rows.append(r)
    if not rows:
        raise ValueError("no paired tasks")
    return rows


def flips(rows):
    return sum(r["new"] > r["old"] for r in rows), sum(r["new"] < r["old"] for r in rows)


def wake(rows, gmin=1):
    fixed, broke = flips([r for r in rows if r.get("applied", True)])
    return {"keep": fixed - broke >= gmin, "fixed": fixed, "broke": broke, "n": len(rows)}


def margin(n, rho, z=1.0):
    """Net loss an unchanged setup shows by chance on n paired tasks: one standard deviation at z=1."""
    return math.ceil(z * math.sqrt(rho * n))


def sleep(rows, rho, adds=True, tokens_old=None, tokens_new=None):
    rows = [r for r in rows if r.get("applied", True)]  # untouched tasks are rerun noise, never credit
    if not rows:
        return {"keep": False, "net": 0, "rho": rho, "sources": {}}
    sources, total, ok = {}, 0, True
    for name in sorted({str(r.get("source", "")) for r in rows}):
        part = [r for r in rows if str(r.get("source", "")) == name]
        fixed, broke = flips(part)
        m = margin(len(part), rho)
        sources[name] = {"fixed": fixed, "broke": broke, "n": len(part), "margin": m}
        ok = ok and fixed - broke >= -m
        total += fixed - broke
    cheaper = tokens_old is not None and tokens_new is not None and tokens_new < tokens_old
    enough = total >= (1 if adds else 0) or (total >= 0 and cheaper)
    return {"keep": ok and enough, "net": total, "rho": rho, "sources": sources}


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=("wake", "sleep", "rho"))
    ap.add_argument("file")
    ap.add_argument("--rho", type=float, help="measured A/A disagreement rate (sleep)")
    ap.add_argument("--no-new-rule", action="store_true", help="the edit adds no rule or code, so net 0 is enough")
    ap.add_argument("--tokens-old", type=float)
    ap.add_argument("--tokens-new", type=float)
    a = ap.parse_args(argv)
    if a.stage == "sleep" and (a.rho is None or not 0 <= a.rho <= 1):
        ap.error("sleep needs --rho between 0 and 1; measure it with the rho stage")
    try:
        rows = read(a.file)
    except (OSError, ValueError) as e:
        print(f"flipgate: {e}", file=sys.stderr)
        return 2
    if a.stage == "rho":
        fixed, broke = flips(rows)
        print(json.dumps({"rho": round((fixed + broke) / len(rows), 3), "n": len(rows)}))
        return 0
    out = wake(rows) if a.stage == "wake" else sleep(rows, a.rho, not a.no_new_rule, a.tokens_old, a.tokens_new)
    print(json.dumps(out))
    return 0 if out["keep"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
