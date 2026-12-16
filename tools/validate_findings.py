"""Validate every seat's findings against the kernel's own review-finding schema."""
from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

import jsonschema

import academic_research_kernel as ark

SCHEMA = Path(ark.__file__).parent / "schemas" / "review-finding.schema.json"


def main() -> int:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    files = sorted(glob.glob("stream/findings-*.json"))
    if not files:
        print("no findings files")
        return 1
    bad = 0
    for f in files:
        doc = json.loads(Path(f).read_text(encoding="utf-8"))
        for item in doc.get("findings", []):
            try:
                jsonschema.validate(item, schema)
            except Exception as exc:
                bad += 1
                print(f"INVALID {f} {item.get('id')}: {str(exc).splitlines()[0][:140]}")
    print(f"checked {len(files)} files; invalid findings: {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
