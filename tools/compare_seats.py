"""Compare two seats' findings: per-statement verdict agreement, machine-readable.

Reads findings JSON files (ARK's schema: findings[].issue_key + claim starting with
SUPPORTED / REFUTED / UNCERTAIN) and reports agreement over the statements both seats
answered.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

VERDICTS = ("SUPPORTED", "REFUTED", "UNCERTAIN")


def load(path: Path) -> dict[str, str]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for f in doc.get("findings", []):
        claim = str(f.get("claim", "")).strip()
        head = claim.split()[0].strip("*:：").upper() if claim else ""
        out[f.get("issue_key") or f.get("id")] = next((v for v in VERDICTS if v in head), "OTHER")
    return out


def main() -> int:
    if len(sys.argv) < 3:
        print("usage: compare_seats.py a.json b.json [--out out.json]")
        return 2
    a_p, b_p = Path(sys.argv[1]), Path(sys.argv[2])
    out_p = None
    if "--out" in sys.argv:
        out_p = Path(sys.argv[sys.argv.index("--out") + 1])
    a, b = load(a_p), load(b_p)
    common = sorted(set(a) & set(b))
    rows = [dict(key=k, a=a[k], b=b[k], agree=a[k] == b[k]) for k in common]
    agree = sum(1 for r in rows if r["agree"])
    res = dict(
        seat_a=str(a_p), seat_b=str(b_p),
        statements_a=len(a), statements_b=len(b), common=len(common),
        agree=agree, disagree=[r for r in rows if not r["agree"]],
        agreement_rate=round(agree / len(common), 3) if common else None,
        only_a=sorted(set(a) - set(b)), only_b=sorted(set(b) - set(a)),
        rows=rows,
    )
    text = [f"{'key':6s} {'A':12s} {'B':12s} agree"]
    for r in rows:
        text.append(f"{r['key']:6s} {r['a']:12s} {r['b']:12s} {r['agree']}")
    print("\n".join(text))
    print(f"\nagreement {agree}/{len(common)} = {res['agreement_rate']}")
    if out_p:
        out_p.write_text(json.dumps(res, indent=2), encoding="utf-8")
        print("wrote", out_p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
