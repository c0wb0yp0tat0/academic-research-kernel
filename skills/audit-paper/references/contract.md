# Paper Audit & Research Workflow Output Contract (`v3.2.0`)

Preparation and single-paper analysis use `--project <dir>`. Comparison reads two completed project directories and writes to its own `--output <dir>`:

1. `academic-research-kernel research prepare <local-path-url-or-doi> --project <dir>`
   - Writes `manifest.json` for source intake and failures, `documents.json` for parsed content and SHA-256 digests, and `reading.md`, `locations.html` and `workflow-state.json` for review.
2. `academic-research-kernel research finish --project <dir> --candidate <candidate.json>` (and `research replay --project <dir>`)
   - Validates candidate fields against `paper-extraction.schema.json` and source locators against `documents.json`. Writes `extraction.json`, `validation.json`, `results.json`, `ingestion-receipts.json`, and `report.md`/`report.html` under `runs/<run-id>/`. `latest.json` points to the current run and its completion receipt; replay reuses saved `candidate.json` and rechecks the prepared sources.
3. `academic-research-kernel research compare <left> <right> --analysis <json> --output <dir>`
   - Validates the supplied alignment against `paper-comparison.schema.json`; writes `comparison.json`, `comparison.md`, and `comparison.html` for two completed projects.

## Provenance & Lineage Discipline

- Never fabricate missing degrees of freedom, sample sizes, or standard deviations; record missing inputs as `inconclusive`.
- SQLite provenance (`research_lineage_trace` with `db_path`) recomputes `payload_sha256` across target and ancestor rows in `artifacts`, returning `verification_status: "intact"`, `"corrupted"`, or `"missing_input"` alongside `root_ancestors` and `chain_length`.
- Inline lineage graphs without stored content hashes return `verification_status: "unchecked"`.
