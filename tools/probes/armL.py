"""Arm L — is the elephant corpus a lever for collision testing?

Pre-registered before measurement:
  unit        one identifier occurrence in the elephant's own record files
  metric      identifiers reused with conflicting content, per 100 occurrences
  baseline    the estate's own rate: 87 colliding ids / 611 claims = 14.24 per 100
  falsifier   rate < 2.0 per 100 — then the corpus is not a lever and Arm L answers no
  discriminator   >= 14.24 lever confirmed; 2.0-14.24 partial

No interpretation after the number. The rows are printed so anyone can recount them.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ID_KEYS = ("id", "claim_id", "claimId", "test_id", "pin_id", "sheet_id", "module_id", "receipt_id")
BASELINE = 14.24
FALSIFIER = 2.0


def json_ids(obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ID_KEYS and isinstance(v, str):
                out.append((v, hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]))
            else:
                json_ids(v, out)
    elif isinstance(obj, list):
        for v in obj:
            json_ids(v, out)


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "../tree-arkfix")
    occurrences = []
    files = 0
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".json", ".md", ".yml", ".yaml", ".py"):
            continue
        if any(part in {"__pycache__", ".git"} for part in p.parts):
            continue
        files += 1
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        if p.suffix == ".json":
            try:
                json_ids(json.loads(text), occurrences)
                continue
            except Exception:
                pass
        for m in re.finditer(r"def (test_[a-zA-Z0-9_]+)", text):
            occurrences.append((m.group(1), hashlib.sha256(p.name.encode()).hexdigest()[:16]))
        for m in re.finditer(r'"([A-Z]{1,3}-\d{1,4})"', text):
            occurrences.append((m.group(1), hashlib.sha256(text[max(0, m.start() - 120):m.start() + 120].encode()).hexdigest()[:16]))

    by_id = defaultdict(set)
    for cid, h in occurrences:
        by_id[cid].add(h)
    reused = {k: len(v) for k, v in by_id.items() if len(v) > 1}
    total = len(occurrences)
    rate = (len(reused) / total * 100) if total else 0.0

    if rate < FALSIFIER:
        verdict = "NOT_A_LEVER"
    elif rate >= BASELINE:
        verdict = "LEVER_CONFIRMED"
    else:
        verdict = "PARTIAL"

    rows = [dict(id=k, distinct=v) for k, v in sorted(reused.items(), key=lambda kv: -kv[1])[:20]]
    result = dict(
        unit="identifier occurrences in the elephant tree",
        files_scanned=files,
        occurrences=total,
        distinct_ids=len(by_id),
        reused_with_conflict=len(reused),
        rate_per_100=round(rate, 2),
        baseline=dict(rate_per_100=BASELINE, numerator=87, denominator=611),
        falsifier=dict(rate_below=FALSIFIER),
        verdict=verdict,
        top=rows,
        summary=("%d of %d identifier occurrences (%d ids) carry conflicting content: %.2f per 100, "
                 "against the estate's %.2f per 100. Verdict %s."
                 % (len(reused), total, len(by_id), rate, BASELINE, verdict)),
    )
    Path("armL.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("files_scanned", "occurrences", "reused_with_conflict",
                                             "rate_per_100", "verdict", "summary")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
