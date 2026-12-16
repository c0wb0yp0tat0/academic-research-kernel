"""Arm C on a fresh seat: peer merge commutativity, idempotency, conflict.

Runs with the released ARK 3.2.0 CLI; writes armC.json for the artifact upload.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ARK = shutil.which("academic-research-kernel") or "academic-research-kernel"


def run(*args: str):
    p = subprocess.run([ARK, "ledger", *args], capture_output=True, text=True)
    return p.returncode, ((p.stdout or "").strip() or (p.stderr or "").strip())


def seed(db: Path, ids, prefix="c"):
    run("--db", str(db), "--action", "register-artifact", "--artifact-id", "A1",
        "--artifact-kind", "data_snapshot", "--payload-json", json.dumps({"path": "p", "sha256": "0" * 64}))
    for i in ids:
        run("--db", str(db), "--action", "add-claim", "--claim-id", f"{prefix}{i:03d}",
            "--claim-type", "generic_claim", "--text", f"{prefix} {i}", "--artifact-id", "A1",
            "--locator", f"p:{i}")


def count(db: Path) -> int:
    con = sqlite3.connect(str(db))
    try:
        return con.execute("select count(*) from claims").fetchone()[0]
    finally:
        con.close()


def digest(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("graph_digest")
    except Exception:
        return None


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="armc_"))
    a, b = work / "a.db", work / "b.db"
    seed(a, range(0, 10))
    seed(b, range(10, 20))
    eb = work / "b.json"
    run("--db", str(b), "--action", "export-ceg", "--output", str(eb))

    run("--db", str(a), "--action", "import-ceg", "--payload-file", str(eb))
    ab = work / "ab.json"
    run("--db", str(a), "--action", "export-ceg", "--output", str(ab))

    a2, b2 = work / "a2.db", work / "b2.db"
    shutil.copy(a, a2)
    shutil.copy(b, b2)
    ea = work / "a.json"
    run("--db", str(a2), "--action", "export-ceg", "--output", str(ea))
    run("--db", str(b2), "--action", "import-ceg", "--payload-file", str(ea))
    ba = work / "ba.json"
    run("--db", str(b2), "--action", "export-ceg", "--output", str(ba))

    before = count(a)
    run("--db", str(a), "--action", "import-ceg", "--payload-file", str(eb))
    after = count(a)

    c = work / "c.db"
    run("--db", str(c), "--action", "register-artifact", "--artifact-id", "A1",
        "--artifact-kind", "data_snapshot", "--payload-json", json.dumps({"path": "p", "sha256": "0" * 64}))
    run("--db", str(c), "--action", "add-claim", "--claim-id", "c005", "--claim-type",
        "generic_claim", "--text", "divergent", "--artifact-id", "A1", "--locator", "p:5")
    ec = work / "c.json"
    run("--db", str(c), "--action", "export-ceg", "--output", str(ec))
    rc_conf, out_conf = run("--db", str(a), "--action", "import-ceg", "--payload-file", str(ec))
    n_conf = count(a)

    res = dict(
        platform=sys.platform,
        d_ab=digest(ab), d_ba=digest(ba),
        commutative=(digest(ab) is not None and digest(ab) == digest(ba)),
        bytes_equal=(ab.read_bytes() == ba.read_bytes()),
        claims_before_double=before, claims_after_double=after,
        idempotent=(before == after),
        conflict_rc=rc_conf, conflict_claims=n_conf,
        conflict_refused=(rc_conf != 0 and n_conf == after),
        conflict_message=out_conf[:200],
    )
    Path("armC.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    ok = res["commutative"] and res["bytes_equal"] and res["idempotent"] and res["conflict_refused"]
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
