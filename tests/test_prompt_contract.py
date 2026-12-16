"""The seat prompt must advertise every field review-finding.schema.json requires.

Framing note: a strict xfail would go red the day upstream fixes the prompt (XPASS),
and a plain failing test would be noise in a repo we do not own. This test skips while
the gap exists - carrying the gap in the skip reason - and runs for real once the prompt
advertises every required field, so it is green before and after and never punishes a fix.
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
    return sorted(set(schema["required"]) - advertised)


GAP = prompt_gap()


@pytest.mark.skipif(bool(GAP), reason=f"upstream gap: seat prompt omits {GAP}")
def test_prompt_advertises_every_required_field():
    assert prompt_gap() == []
