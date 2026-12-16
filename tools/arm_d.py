"""Arm D on a seat: namespaced federation — order, association, overlap, refusal."""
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
N, PER, SHARED = 6, 20, 10


def run(*args: str):
    p = subprocess.run([ARK, "ledger", *args], capture_output=True, text=True)
    return p.returncode, ((p.stdout or "").strip() or (p.stderr or "").strip())


def mk_ledger(path: Path, tag: str, divergent: bool = False) -> None:
    run("--db", str(path), "--action", "register-artifact", "--artifact-id", "A1",
        "--artifact-kind", "data_snapshot", "--payload-json", json.dumps({"path": "p", "sha256": "0" * 64}))
    for j in range(PER):
        run("--db", str(path), "--action", "add-claim", "--claim-id", f"{tag}/c{j:02d}",
            "--claim-type", "generic_claim", "--text", f"{tag} claim {j}", "--artifact-id", "A1",
            "--locator", f"p:{j}")
    for k in range(SHARED):
        text = f"shared proposition {k}" if not (divergent and k == 3) else "divergent proposition 3"
        run("--db", str(path), "--action", "add-claim", "--claim-id", f"S/{k:02d}",
            "--claim-type", "generic_claim", "--text", text, "--artifact-id", "A1", "--locator", f"s:{k}")


def do_merge(target: Path, payloads) -> int:
    for payload in payloads:
        rc, _ = run("--db", str(target), "--action", "import-ceg", "--payload-file", str(payload))
        if rc:
            return rc
    return 0


def digest(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("graph_digest")
    except Exception:
        return None


def count(db: Path) -> int:
    con = sqlite3.connect(str(db))
    try:
        return con.execute("select count(*) from claims").fetchone()[0]
    finally:
        con.close()


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="armd_"))
    exports = []
    for i in range(N):
        p = work / f"l{i}.db"
        mk_ledger(p, f"L{i}")
        e = work / f"l{i}.json"
        run("--db", str(p), "--action", "export-ceg", "--output", str(e))
        exports.append(e)

    plain = work / "plain.db"
    do_merge(plain, exports)
    e_plain = work / "plain.json"
    run("--db", str(plain), "--action", "export-ceg", "--output", str(e_plain))

    rev = work / "rev.db"
    do_merge(rev, list(reversed(exports)))
    e_rev = work / "rev.json"
    run("--db", str(rev), "--action", "export-ceg", "--output", str(e_rev))

    parts = []
    for pair in ((0, 1), (2, 3), (4, 5)):
        p = work / f"part{pair[0]}{pair[1]}.db"
        do_merge(p, [exports[pair[0]], exports[pair[1]]])
        e = work / f"part{pair[0]}{pair[1]}.json"
        run("--db", str(p), "--action", "export-ceg", "--output", str(e))
        parts.append(e)
    dia = work / "diamond.db"
    do_merge(dia, parts)
    e_dia = work / "diamond.json"
    run("--db", str(dia), "--action", "export-ceg", "--output", str(e_dia))

    div = work / "div.db"
    mk_ledger(div, "L0", divergent=True)
    e_div = work / "div.json"
    run("--db", str(div), "--action", "export-ceg", "--output", str(e_div))
    before = count(plain)
    rc_div, _ = run("--db", str(plain), "--action", "import-ceg", "--payload-file", str(e_div))
    after = count(plain)

    digests = {"plain": digest(e_plain), "reverse": digest(e_rev), "diamond": digest(e_dia)}
    shas = {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in
            (("plain", e_plain), ("reverse", e_rev), ("diamond", e_dia))}
    res = dict(platform=sys.platform, expected=N * PER + SHARED,
               counts={"plain": count(plain), "reverse": count(rev), "diamond": count(dia)},
               digests=digests,
               one_digest=len(set(digests.values())) == 1 and None not in digests.values(),
               one_byte_form=len(set(shas.values())) == 1,
               divergent_rc=rc_div, divergent_unchanged=(before == after),
               divergent_refused=(rc_div != 0 and before == after))
    Path("armD.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    ok = res["one_digest"] and res["one_byte_form"] and res["divergent_refused"] and all(
        v == res["expected"] for v in res["counts"].values())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
