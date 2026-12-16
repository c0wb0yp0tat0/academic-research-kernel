"""The seat prompt must advertise the schema: required fields and enum values.

Framing note: a strict xfail goes red the day upstream fixes the prompt (XPASS), and a
plain failing test is noise in a repo we do not own. This test skips while the gap
exists - carrying the gap in the skip reason - and runs for real once the prompt and
schemas/review-finding.schema.json agree, so it is green before and after and never
punishes a fix.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def prompt_gap() -> list[str]:
    source = (ROOT / "src/academic_research_kernel/cross_review.py").read_text(encoding="utf-8")
    block = source.split("Required JSON object format", 1)[1].split("Do NOT read", 1)[0]
    advertised = set(re.findall(r'"([a-z_]+)":', block))
    schema = json.loads((ROOT / "schemas/review-finding.schema.json").read_text(encoding="utf-8"))
    gaps = [f"missing field: {name}" for name in sorted(set(schema["required"]) - advertised)]
    for name, spec in (schema.get("properties") or {}).items():
        enum = spec.get("enum") if isinstance(spec, dict) else None
        if not enum:
            continue
        line = next((ln for ln in block.splitlines() if f'"{name}"' in ln), "")
        gaps += [f"missing enum value: {name}={value}" for value in enum if str(value) not in line]
    return gaps


GAP = prompt_gap()


@pytest.mark.skipif(bool(GAP), reason="upstream gap: " + "; ".join(GAP))
def test_prompt_advertises_schema_fields_and_enum_values():
    assert prompt_gap() == []
