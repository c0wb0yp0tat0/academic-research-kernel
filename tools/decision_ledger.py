"""Read a stream's splits instead of its status.

`cross-review synthesize` reports CONVERGED from challenge bookkeeping: a run can be green
while five items sit at 2-to-1. The receipt is right about what it did and silent about what
the panel concluded, so the consumer reads the verdicts itself.

This tool applies the ambiguity gate to a finished stream and writes the decision ledger:
one row per issue, the gate's state and pick, and the reason. It is the consumer half of
the contract - the kernel keeps the record, this reads the meaning out of it.

usage:
    decision_ledger.py <stream-dir> <ambiguity.json> [--out decision-ledger.json]

The ambiguity file is a pre-vote rating from a model that did not vote:
    {"rater": "...", "ratings": {"S1": 0, ...}, "average": {"S1": 0.0, ...}}
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from academic_research_kernel.ambiguity_gate import VERDICTS, gate

MISSING = "MISSING"


def read_votes(stream: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for f in sorted(stream.glob("findings-*.json")):
        seat = f.stem.replace("findings-", "")
        doc = json.loads(f.read_text(encoding="utf-8"))
        items = doc.get("findings", doc) if isinstance(doc, dict) else doc
        for x in items or []:
            claim = (x.get("claim") or "").strip().upper()
            key = x.get("issue_key")
            if not key:
                continue
            for v in VERDICTS:
                if claim.startswith(v):
                    out.setdefault(key, {})[seat] = v
                    break
    return out


def build(stream: Path, ratings: dict, quorum: int = 2) -> dict:
    votes_by_issue = read_votes(stream)
    seats = sorted({s for d in votes_by_issue.values() for s in d})
    rows = []
    for key in sorted(votes_by_issue):
        votes = [votes_by_issue[key].get(s, MISSING) for s in seats]
        ambiguity = float((ratings.get("average") or {}).get(key, 0.0))
        out = gate(votes, ambiguity, quorum=quorum)
        rows.append({
            "issue_key": key,
            "votes": dict(Counter(v for v in votes if v != MISSING)),
            "seats": len(seats),
            "ambiguity": ambiguity,
            "state": out["state"],
            "verdict": out["verdict"],
            "margin": out["margin"],
            "reason": out["reason"],
        })
    return {
        "stream": str(stream),
        "rater": ratings.get("rater"),
        "quorum": quorum,
        "decided": sum(1 for r in rows if r["verdict"] is not None),
        "contested": sum(1 for r in rows if r["state"] == "contested"),
        "undecided": sum(1 for r in rows if r["state"] == "undecided"),
        "rows": rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stream", type=Path)
    ap.add_argument("ambiguity", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--quorum", type=int, default=2)
    args = ap.parse_args()

    ratings = json.loads(args.ambiguity.read_text(encoding="utf-8"))
    ledger = build(args.stream, ratings, quorum=args.quorum)
    out = args.out or (args.stream / "decision-ledger.json")
    out.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"{'issue':<6}{'votes':<24}{'amb':<6}{'state':<12}{'verdict':<12}reason")
    for r in ledger["rows"]:
        print(f"{r['issue_key']:<6}{str(r['votes'])[:22]:<24}{r['ambiguity']:<6}"
              f"{r['state']:<12}{str(r['verdict']):<12}{r['reason']}")
    print(f"\ndecided {ledger['decided']}/{len(ledger['rows'])}  contested {ledger['contested']}  "
          f"undecided {ledger['undecided']}  -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
