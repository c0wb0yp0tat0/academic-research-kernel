"""Reference seat — a deterministic reviewer that answers adjudication statements from files.

Used as a control against model seats: if a script can settle the statements, they are
machine-answerable; if the script cannot, the statements depend on judgement.

Reads the prompt path given by ARK (it contains "Read the task specification at: ..."),
extracts statement ids (`**S1**`, `**T2**`, ...), evaluates each from the evidence
directory beside the task file, and writes review-<id>.md plus findings-<id>.json.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MODE = sys.argv[1] if len(sys.argv) > 1 else "strict"
PROMPT = Path(sys.argv[2]) if len(sys.argv) > 2 else None


def load(directory: Path, name: str):
    p = directory / name
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def verdict(statement: str, ev: dict) -> tuple[str, str]:
    """Return (verdict, reason). Every branch names the file it read."""
    s = statement.lower()

    if "single" in s and "digest" in s:
        d = ev.get("federated-summary.json")
        if d and d.get("same_digest"):
            return "SUPPORTED", "federated-summary.json: forward and reverse give the same graph_digest"
        return "UNCERTAIN", "no federated summary beside the task"

    if "602" in s or "464" in s:
        d = ev.get("federated-summary.json")
        if d and d.get("claims") == 602 and d.get("edges") == 464:
            return "SUPPORTED", "federated-summary.json records claims 602 and edges 464"
        return "UNCERTAIN", "no summary artifact with those counts beside the task"

    if "failures: 0" in s or "failures" in s and "agree" in s:
        d = ev.get("collision-census.json")
        if d and d.get("conflicting", 0) > 0:
            return "REFUTED", (f"collision-census.json: {d['conflicting']} of {d['reused']} reused ids "
                               f"carry conflicting text, so zero write failures does not mean agreement")
        return "UNCERTAIN", "collision census absent"

    if "canonicalis" in s or "unicode" in s or "whitespace" in s:
        d = ev.get("hunches.json")
        if d and d.get("unicode_same_id", {}).get("digests_equal"):
            return "SUPPORTED", "hunches.json: NFC and NFD exports carry the same digest"
        return "UNCERTAIN", "no canonicalisation probe beside the task"

    if "independent of the claim ids" in s or "independent of claim ids" in s:
        d = ev.get("hunches.json")
        if d and d.get("names", {}).get("names_matter"):
            return "REFUTED", "hunches.json: identical text under different ids gives different digests"
        return "UNCERTAIN", "no naming probe beside the task"

    if "twice" in s or "idempot" in s:
        d = ev.get("armB.json")
        if d and d.get("import_idempotent"):
            return "SUPPORTED", "armB.json: import twice leaves the count and digest unchanged"
        return "UNCERTAIN", "no replay artifact beside the task"

    if "decision" in s and ("merge" in s or "federat" in s):
        d = ev.get("armE.json")
        if d and d.get("a_then_b", {}).get("rcs"):
            rcs = d["a_then_b"]["rcs"]
            if any(rc != 0 for rc in rcs):
                return "REFUTED", "armE.json: the second decision import is refused (non-monotonic sequences)"
        return "UNCERTAIN", "no decision-merge artifact beside the task"

    if "creator" in s or "named alex" in s or "person who" in s:
        return "UNCERTAIN", "no artifact on disk records authorship of a ledger"

    return "UNCERTAIN", "no check available for this statement"


def main() -> int:
    if not PROMPT or not PROMPT.is_file():
        print("no prompt path", file=sys.stderr)
        return 2
    text = PROMPT.read_text(encoding="utf-8")
    m = re.search(r"task specification at:\s*(.+\.md)", text)
    if not m:
        print("no task path in prompt", file=sys.stderr)
        return 2
    task = Path(m.group(1).strip())
    if not task.is_file():
        task = (PROMPT.parent / task.name)
    task_text = task.read_text(encoding="utf-8")
    evidence = task.parent / "evidence"
    ev = {name: load(evidence, name) for name in
          ("federated-summary.json", "collision-census.json", "hunches.json", "armB.json", "armE.json")}

    ids = re.findall(r"\*\*([ST]\d)\*\*", task_text)
    findings = []
    lines = [f"# Review — reference seat ({MODE})", ""]
    for sid in ids:
        idx = task_text.find(f"**{sid}**")
        statement = task_text[idx: idx + 400].split("\n")[0]
        v, reason = verdict(statement, ev)
        if MODE == "lenient" and v == "UNCERTAIN" and reason.startswith("no "):
            v = "UNCERTAIN"
        findings.append(dict(id=sid, target=f"fixtures/{sid}.md", issue_key=sid,
                             polarity="present", severity="P2",
                             claim=f"{v} — {reason}", evidence=[reason.split(":")[0]]))
        lines.append(f"- {sid}: {v} — {reason}")

    out = Path(re.search(r"Write your full human-readable review report to:\s*(.+)", text).group(1).strip())
    fout = Path(re.search(r"Write your structured findings JSON to:\s*(.+)", text).group(1).strip())
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    fout.write_text(json.dumps({"findings": findings}, indent=2), encoding="utf-8")
    print(f"reference seat {MODE}: {len(findings)} findings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
