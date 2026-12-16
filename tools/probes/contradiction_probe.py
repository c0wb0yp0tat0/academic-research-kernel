"""Forced contradiction: what the protocol does with a detected disagreement.

Two scripted seats assert opposite polarity on one issue_key. The probe records what
happens and fails if the behaviour differs from the one measured on 3.2.0, so the day
contradiction routing or the unresolved counters change, this probe says so.

Measured on 3.2.0:
  merge: contradiction_count 1, planned_challenges 0, skipped_challenges 1
  challenge-plan.json: []
  synthesize: status UNRESOLVED_CONTESTED, CLI unresolved_count 0,
              receipt convergence.unresolved_issues_count 1
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ARK = shutil.which("academic-research-kernel") or "academic-research-kernel"

SEAT = '''import json, sys
from pathlib import Path
mode, prompt = sys.argv[1], Path(sys.argv[2])
text = prompt.read_text(encoding="utf-8")
out = Path(text.split("review report to:")[1].split("\\n")[0].strip())
fnd = Path(text.split("findings JSON to:")[1].split("\\n")[0].strip())
polarity = "present" if mode == "A" else "absent"
claim = ("the cache eviction test is missing a boundary case" if mode == "A"
         else "the cache eviction test does not need a boundary case")
out.write_text("# seat %s\\n\\nverdict: %s\\n" % (mode, claim), encoding="utf-8")
fnd.write_text(json.dumps({"findings": [dict(
    id="F1", target="bot/cache.py", issue_key="cache-eviction-boundary", kind="bug",
    polarity=polarity, severity="P1", claim=claim, evidence=["bot/cache.py:42"])]}, indent=2), encoding="utf-8")
'''


def ark(*args, cwd):
    return subprocess.run([ARK, "cross-review", *args], capture_output=True, text=True, cwd=cwd)


def main() -> int:
    work = Path.cwd() / "_contradiction"
    if work.exists():
        shutil.rmtree(work)
    stream = work / "stream"
    stream.mkdir(parents=True)
    (work / "seat.py").write_text(SEAT, encoding="utf-8")
    (stream / "seat.py").write_text(SEAT, encoding="utf-8")
    (work / "models.json").write_text(json.dumps([
        {"id": "seatA", "executor": "command", "cmd": ["python", "seat.py", "A", "{prompt_path}"]},
        {"id": "seatB", "executor": "command", "cmd": ["python", "seat.py", "B", "{prompt_path}"]},
    ], indent=2), encoding="utf-8")
    (work / "task.md").write_text(
        "# Contradiction task\n\nOne statement: the cache eviction test needs a boundary case. "
        "Answer present or absent.\n", encoding="utf-8")

    plan = ark("stream", "--stage", "plan", "--task", "task.md", "--models-file", "models.json", cwd=work)
    merge = ark("stream", "--stage", "merge", "--task", "task.md", cwd=work)
    chal = ark("stream", "--stage", "challenge", "--task", "task.md", cwd=work)
    synth = ark("stream", "--stage", "synthesize", "--task", "task.md", cwd=work)

    merge_stats = json.loads(merge.stdout)["stats"] if merge.returncode == 0 else {}
    challenge_plan = json.loads((stream / "challenge-plan.json").read_text(encoding="utf-8")) \
        if (stream / "challenge-plan.json").exists() else None
    synth_doc = json.loads(synth.stdout) if synth.returncode == 0 else {}
    receipt = (synth_doc.get("receipt") or {}).get("convergence") or {}

    observed = dict(
        contradictions=merge_stats.get("contradiction_count"),
        planned=(json.loads(merge.stdout).get("planned_challenges") if merge.returncode == 0 else None),
        skipped=(json.loads(merge.stdout).get("skipped_challenges") if merge.returncode == 0 else None),
        challenge_plan_empty=(challenge_plan == []),
        cli_unresolved=synth_doc.get("unresolved_count"),
        receipt_unresolved=receipt.get("unresolved_issues_count"),
        status=synth_doc.get("convergence_status"),
        plan_rc=plan.returncode, challenge_rc=chal.returncode,
    )
    expected = dict(contradictions=1, planned=0, skipped=1, challenge_plan_empty=True,
                    cli_unresolved=0, receipt_unresolved=1, status="UNRESOLVED_CONTESTED")
    drift = {k: (expected[k], observed[k]) for k in expected if observed.get(k) != expected[k]}

    result = dict(observed=observed, expected=expected, drift=drift,
                  counter_disagreement=(observed["cli_unresolved"] != observed["receipt_unresolved"]))
    Path("contradiction.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0 if not drift else 1


if __name__ == "__main__":
    sys.exit(main())
