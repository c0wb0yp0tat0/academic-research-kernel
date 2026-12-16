"""Report the seat-prompt / schema gap as JSON. Never fails, so it can run anywhere.

Pairs with tests/test_prompt_contract.py: the test skips while the gap exists, this
reporter says exactly what is missing so a reader does not have to unpack a skip reason.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def gap() -> dict:
    source = (ROOT / "src/academic_research_kernel/cross_review.py").read_text(encoding="utf-8")
    block = source.split("Required JSON object format", 1)[1].split("Do NOT read", 1)[0]
    advertised = set(re.findall(r'"([a-z_]+)":', block))
    schema = json.loads((ROOT / "schemas/review-finding.schema.json").read_text(encoding="utf-8"))
    missing_fields = sorted(set(schema["required"]) - advertised)
    missing_values = {}
    for name, spec in (schema.get("properties") or {}).items():
        enum = spec.get("enum") if isinstance(spec, dict) else None
        if not enum:
            continue
        line = next((ln for ln in block.splitlines() if f'"{name}"' in ln), "")
        absent = [str(v) for v in enum if str(v) not in line]
        if absent:
            missing_values[name] = absent
    return dict(missing_fields=missing_fields, missing_enum_values=missing_values,
                conformant=not missing_fields and not missing_values)


if __name__ == "__main__":
    report = gap()
    print(json.dumps(report, indent=2))
    sys.exit(0)
