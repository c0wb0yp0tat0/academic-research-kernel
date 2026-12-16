"""The dispute ledger: a parked contradiction becomes a record that someone must answer.

The kernel detects contradictions and does not route them - measured: merge reports
contradiction_count 1 with planned 0 and skipped 1, and the challenge plan is empty. So the
consumer keeps the dispute itself: both assertions become claims, linked with `contradicts`,
and a decision names the adjudication as pending. When a seat later answers, the decision is
corrected - which is the only way the number "adjudicated per epoch" can move.

usage: dispute_ledger.py <stream-dir> <db> <prefix>
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ARK = os.environ.get("ARK_BIN") or "academic-research-kernel"


def ark(*args):
    return subprocess.run([ARK, "ledger", *args], capture_output=True, text=True)


def main() -> int:
    stream = Path(sys.argv[1] if len(sys.argv) > 1 else "stream")
    db = sys.argv[2] if len(sys.argv) > 2 else "ark-disputes.db"
    prefix = sys.argv[3] if len(sys.argv) > 3 else "D"
    scope = os.environ.get("RUN_SCOPE", "").strip()
    scope_slug = "".join(c if c.isalnum() else "-" for c in scope)[:24]
    art_id = f"{prefix}-REG" + (f"-{scope_slug}" if scope else "")
    registry = json.loads((stream / "issue-registry.json").read_text(encoding="utf-8"))
    contradictions = registry.get("contradictions") or []

    digest = hashlib.sha256((stream / "issue-registry.json").read_bytes()).hexdigest()
    r = ark("--db", db, "--action", "register-artifact", "--artifact-id", art_id,
            "--artifact-kind", "data_snapshot",
            "--payload-json", json.dumps({"sha256": digest, "path": str(stream / "issue-registry.json").replace("\\", "/"),
                                          "contradictions": len(contradictions)}))
    if r.returncode != 0:
        print("artifact refused", (r.stderr or r.stdout)[-300:])
        return 1

    opened = 0
    for i, c in enumerate(contradictions, 1):
        claims = c.get("claims") or []
        if len(claims) < 2:
            continue
        ids = []
        for j, side in enumerate(claims[:2], 1):
            cid = f"{prefix}-{scope_slug}-{i:02d}-{j}" if scope else f"{prefix}-{i:02d}-{j}"
            rr = ark("--db", db, "--action", "add-claim", "--claim-id", cid,
                     "--claim-type", "empirical_finding",
                     "--text", "%s asserts: %s" % (side.get("model"), side.get("claim")),
                     "--artifact-id", art_id, "--locator", f"I{i:02d}/{side.get('model')}")
            if rr.returncode != 0:
                print("claim refused", cid, (rr.stderr or rr.stdout)[-200:])
                return 1
            ids.append(cid)
        link = ark("--db", db, "--action", "link-claims", "--claim-id", ids[0],
                   "--target-claim-id", ids[1], "--relation", "contradicts")
        print("dispute", c.get("issue_id"), ids, "link rc", link.returncode)
        opened += 1

    d = ark("--db", db, "--action", "record-decision", "--decision-id", f"{prefix.lower()}-adj1",
            "--title", "Adjudication pending for %d parked contradiction(s)" % opened,
            "--status", "active",
            "--rationale", "The kernel detects and parks contradictions (planned 0, skipped 1, empty challenge plan). "
                           "This decision exists so the parking is visible and countable; it is corrected when a seat answers.")
    print("decision rc", d.returncode)

    for action in ("validate-ceg", "validate-decisions"):
        v = ark("--db", db, "--action", action)
        ok = '"valid": true' in (v.stdout or "")
        print(action, "valid" if ok else "INVALID")
        if not ok:
            return 1

    exp = ark("--db", db, "--action", "export-ceg")
    Path("disputes-ceg.json").write_text(exp.stdout, encoding="utf-8")
    summary = dict(contradictions=len(contradictions), opened=opened,
                   adjudicated=0, pending=opened,
                   rule="adjudicated per epoch; target is zero unlooked-at contradictions, not zero contradictions")
    Path("disputes.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
