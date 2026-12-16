"""Render any ledger as a human-readable report. A byproduct, not a deliverable.

usage: report_from_ledger.py <db> [out.md]

No groups, no editorial voice: every claim as the kernel stores it, every decision with its
rationale, in id order. If a run makes a ledger, it can make this.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path


def load(db: Path):
    con = sqlite3.connect(db)
    claims = []
    for cid, text, status, meta in con.execute(
            "select claim_id, claim_text, status, metadata_json from claims order by claim_id"):
        try:
            m = json.loads(meta or "{}")
        except Exception:
            m = {}
        claims.append((cid, status, m.get("claim_type") or m.get("type") or "claim", text))
    decisions = []
    for did, title, verdict, meta in con.execute(
            "select decision_id, title, verdict, metadata_json from decisions order by decision_id"):
        try:
            m = json.loads(meta or "{}")
        except Exception:
            m = {}
        decisions.append((did, title, verdict, m.get("rationale") or ""))
    con.close()
    return claims, decisions


def main() -> int:
    db = Path(sys.argv[1] if len(sys.argv) > 1 else "ark-runs.db")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "REPORT.md")
    claims, decisions = load(db)
    lines = ["# Ledger report — %s" % db.name, "",
             "%d claims, %d decisions, rendered from the database itself." % (len(claims), len(decisions)), ""]
    if claims:
        lines += ["## Claims", ""]
        lines += [("- **%s** (%s, %s) — %s" % (cid, ctype, status, text)) for cid, status, ctype, text in claims]
        lines.append("")
    if decisions:
        lines += ["## Decisions", ""]
        lines += [("- **%s** — %s. %s" % (did, title, rationale)) for did, title, verdict, rationale in decisions]
        lines.append("")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("wrote %s (%d claims, %d decisions)" % (out, len(claims), len(decisions)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
