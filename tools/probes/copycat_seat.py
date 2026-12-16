"""Copycat seat — a second implementation of the seat contract, written from the spec only.

Kept deliberately different from tools/reference_seat.py: no shared helpers, no keyword
table, one switch per statement id, and evidence read straight from the fixtures named in
the task. Divergence between the two implementations is the measurement of specification
ambiguity, not of model skill.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

VERDICT_PREFIX = ("SUPPORTED", "REFUTED", "UNCERTAIN")


def read_evidence(task_path: Path) -> dict:
    base = task_path.parent / "evidence"
    got = {}
    for name in ("federated-summary.json", "collision-census.json", "hunches.json",
                 "armB.json", "armE.json"):
        try:
            got[name] = json.loads((base / name).read_text(encoding="utf-8"))
        except Exception:
            got[name] = None
    return got


def decide(sid: str, ev: dict) -> tuple[str, str]:
    summary = ev.get("federated-summary.json") or {}
    collisions = ev.get("collision-census.json") or {}
    probes = ev.get("hunches.json") or {}
    replay = ev.get("armB.json") or {}
    decisions = ev.get("armE.json") or {}

    if sid == "S1":
        ok = bool(summary.get("same_digest"))
        return ("SUPPORTED" if ok else "UNCERTAIN",
                "federated-summary.json same_digest=%s" % summary.get("same_digest"))
    if sid == "S2":
        conflicting = collisions.get("conflicting")
        return ("REFUTED" if conflicting else "UNCERTAIN",
                "collision-census.json conflicting=%s" % conflicting)
    if sid in ("S3", "T3"):
        same = (probes.get("unicode_same_id") or {}).get("digests_equal")
        return ("SUPPORTED" if same else "UNCERTAIN",
                "hunches.json unicode_same_id.digests_equal=%s" % same)
    if sid == "S4":
        matter = (probes.get("names") or {}).get("names_matter")
        return ("REFUTED" if matter else "UNCERTAIN",
                "hunches.json names.names_matter=%s" % matter)
    if sid == "S5":
        idem = replay.get("import_idempotent")
        return ("SUPPORTED" if idem else "UNCERTAIN",
                "armB.json import_idempotent=%s" % idem)
    if sid == "S6":
        first = (decisions.get("a_then_b") or {}).get("rcs") or []
        refused = any(rc != 0 for rc in first)
        return ("REFUTED" if refused else "UNCERTAIN",
                "armE.json a_then_b.rcs=%s" % first)
    if sid == "T1":
        ok = summary.get("claims") == 602 and summary.get("edges") == 464
        return ("SUPPORTED" if ok else "UNCERTAIN",
                "federated-summary.json claims=%s edges=%s" % (summary.get("claims"), summary.get("edges")))
    if sid == "T2":
        return "UNCERTAIN", "no artifact in evidence/ records ledger authorship"
    return "UNCERTAIN", "no rule for %s" % sid


def main() -> int:
    prompt = Path(sys.argv[1])
    text = prompt.read_text(encoding="utf-8")
    task = Path(re.search(r"task specification at:\s*(.+\.md)", text).group(1).strip())
    if not task.is_file():
        task = prompt.parent / task.name
    body = task.read_text(encoding="utf-8")
    ev = read_evidence(task)

    findings = []
    for sid in re.findall(r"\*\*([ST]\d)\*\*", body):
        verdict, why = decide(sid, ev)
        findings.append(dict(id="C" + sid, target="fixtures/%s.md" % sid, issue_key=sid,
                             kind="spec_mismatch", polarity="present", severity="P2",
                             claim="%s — %s" % (verdict, why), evidence=[why.split(" ")[0]]))

    out = Path(re.search(r"review report to:\s*(.+)", text).group(1).strip())
    fnd = Path(re.search(r"findings JSON to:\s*(.+)", text).group(1).strip())
    out.write_text("# copycat seat\n\n" + "\n".join("- %s" % f["claim"] for f in findings) + "\n",
                   encoding="utf-8")
    fnd.write_text(json.dumps({"findings": findings}, indent=2), encoding="utf-8")
    print("copycat wrote %d findings" % len(findings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
