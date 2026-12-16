"""Arm K — the evidence-degradation curve.

Withdraw or degrade the fixture that settles a statement, one level at a time, and record
what each implementation answers. The interesting failure is not a missing file (the seats
abstain when a file is absent) but a present file that no longer settles the question.

Levels, applied to the fixture that settles the statement:
  0 intact
  1 file removed
  2 key deleted (file parses, the field is gone)
  3 value nulled
  4 file corrupted (truncated JSON)
  5 contradictory values (answer field true, supporting fields disagree)
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] if (HERE.parents[1] / "fixtures" / "task.md").exists() else HERE.parent / "arkmap" / "deploy"
DEPLOY = ROOT
OUT = HERE / "armK.json"
PY = sys.executable

# statement -> (fixture file, key path used by the seats, "true" value, "false" value)
CASES = {
    "S1": ("federated-summary.json", "same_digest", True, False),
    "S3": ("hunches.json", "unicode_same_id.digests_equal", True, False),
    "S5": ("armB.json", "import_idempotent", True, False),
}


def degrade(doc, dotted, level):
    if level == 0:
        return doc
    if level == 2:
        node = doc
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.get(p, {})
        node.pop(parts[-1], None)
        return doc
    if level == 3:
        node = doc
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = None
        return doc
    if level == 5:
        node = doc
        parts = dotted.split(".")
        for p in parts[:-1]:
            node = node.setdefault(p, {})
        node[parts[-1]] = True
        doc.setdefault("_contradiction", {"note": "answer says true; siblings disagree",
                                          "claims": 0, "edges": 0})
        return doc
    return doc


def build_case(root: Path, sid: str, level: int) -> Path:
    fixture, dotted, _, _ = CASES[sid]
    d = root / f"{sid}-L{level}"
    ev = d / "evidence"
    ev.mkdir(parents=True)
    shutil.copy(DEPLOY / "fixtures/task.md", d / "task.md")
    for name in ("federated-summary.json", "collision-census.json", "hunches.json",
                 "armB.json", "armE.json"):
        src = DEPLOY / "fixtures/evidence" / name
        dst = ev / name
        if name != fixture:
            if src.exists():
                shutil.copy(src, dst)
            continue
        if level == 1:
            continue
        if level == 4:
            dst.write_text('{"truncated": ', encoding="utf-8")
            continue
        doc = json.loads(src.read_text(encoding="utf-8"))
        dst.write_text(json.dumps(degrade(doc, dotted, level), indent=2), encoding="utf-8")
    prompt = d / "prompt.txt"
    prompt.write_text(
        "You are an independent technical reviewer.\n\n"
        "Read the task specification at: %s\n\n"
        "Write your full human-readable review report to: %s\n"
        "Write your structured findings JSON to: %s\n"
        % (d / "task.md", d / "review.md", d / "findings.json"), encoding="utf-8")
    return prompt


def run_seat(script: str, prompt: Path, sid: str) -> dict:
    seat = prompt.parent / "seat.py"
    src = DEPLOY / "tools" / script
    if not src.exists():
        src = DEPLOY / "tools" / "probes" / script
    shutil.copy(src, seat)
    py = PY
    args = [py, str(seat)]
    if "reference" in script:
        args.append("strict")
    args.append(str(prompt))
    p = subprocess.run(args, capture_output=True, text=True,
                       cwd=str(prompt.parent))
    out = prompt.parent / "findings.json"
    if not out.exists():
        return dict(verdict="NO_OUTPUT", stderr=(p.stderr or "")[-160:])
    doc = json.loads(out.read_text(encoding="utf-8"))
    found = {f["issue_key"]: f["claim"].split()[0].strip("*:：") for f in doc["findings"]}
    return dict(verdict=found.get(sid), all=found)


def main() -> int:
    root = HERE / "_armK"
    if root.exists():
        shutil.rmtree(root)
    rows = []
    for sid in CASES:
        for level in range(6):
            prompt = build_case(root, sid, level)
            ref = run_seat("reference_seat.py", prompt, sid)
            cat = run_seat("copycat_seat.py", prompt, sid)
            rows.append(dict(statement=sid, level=level, ref=ref["verdict"], copycat=cat["verdict"]))
    res = dict(cases=CASES, rows=rows, outdir=str(root))
    OUT.write_text(json.dumps(res, indent=2), encoding="utf-8")
    for r in rows:
        print(f"{r['statement']} L{r['level']}  ref={r['ref']:<10} copycat={r['copycat']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
