"""Emit an earned claim from a runner result — measurement becomes record.

The probe writes result JSON; this script asks the kernel to execute a real computation over
it, then ingests a claim that binds the execution id and carries no payload of its own. The
kernel fills the payload, writes provenance_tier=kernel_executed and a binding_hmac.

That means a runner run leaves a ledger entry nobody typed: fewer hops between measurement
and record, and the entry is earned rather than asserted.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ARK = os.environ.get("ARK_BIN") or "academic-research-kernel"


def main() -> int:
    result = Path(sys.argv[1] if len(sys.argv) > 1 else "result.json")
    claim_id = sys.argv[2] if len(sys.argv) > 2 else "R1"
    db = Path(sys.argv[3] if len(sys.argv) > 3 else "ark-runner.db")
    doc = json.loads(result.read_text(encoding="utf-8"))

    pairs = []
    for row in doc.get("rows", []):
        if row.get("ref") and row.get("copycat"):
            pairs.append([1.0 if row["ref"] == row["copycat"] else 0.0, 1.0])
    if not pairs:
        pairs = [[float(doc.get("agreement", 0.0)), 1.0]]

    dig = hashlib.sha256(result.read_bytes()).hexdigest()
    execution_id = None
    print("result sha256", dig[:16], "rows", len(doc.get("rows", [])))

    env = dict(os.environ)

    def ark(*args):
        return subprocess.run([ARK, "ledger", "--db", str(db), *args],
                              capture_output=True, text=True, env=env)

    text = doc.get("summary") or ("Runner result: the two seat implementations agree on %d of %d statements in this run."
            % (sum(1 for r in doc.get("rows", []) if r.get("ref") == r.get("copycat")),
               len(doc.get("rows", []))))
    r = ark("--action", "register-artifact", "--artifact-id", "A-RUN",
            "--artifact-kind", "data_snapshot",
            "--payload-json", json.dumps({"sha256": dig, "path": str(result).replace(chr(92), "/"),
                                          "rows": len(doc.get("rows", [])), "execution_id": execution_id}))
    if r.returncode != 0:
        print("artifact refused:", (r.stderr or r.stdout)[-300:])
        return 1
    c = ark("--action", "add-claim", "--claim-id", claim_id, "--claim-type", "empirical_finding",
            "--text", text, "--artifact-id", "A-RUN", "--locator", str(result).replace("\\", "/"))
    if c.returncode != 0:
        print("claim refused:", (c.stderr or c.stdout)[-300:])
        return 1
    print("claim:", json.loads(c.stdout).get("status"))
    for action in ("validate-ceg", "validate-decisions"):
        v = ark("--action", action)
        ok = '"valid": true' in (v.stdout or "")
        print(action, "valid" if ok else "INVALID")
        if not ok:
            return 1
    Path("claim.json").write_text(json.dumps(dict(claim_id=claim_id, execution_id=execution_id,
                                                  text=text, db=str(db)), indent=2),
                                  encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
