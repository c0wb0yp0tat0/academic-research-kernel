# Distribution, Packaging & Release Gate (`v3.2.0`)

[Home (`README.md`)](../README.md) · [简体中文](distribution-release.zh-CN.md) · [Interactive Portal (`index.html`)](index.html) · [Quick Start](getting-started.md) · [Kernel Architecture](kernel-architecture.md) · [Empirical Case Studies](case-studies.md)

## Package & Extra Layout

`academic-research-kernel` (`3.2.0`) ships as a single pure-Python wheel and reproducible source distribution (`sdist`) supporting Python `3.10`–`3.14`:

```bash
# Core CLI + zero-arg stdio MCP server + statistical & meta-analysis engines
uv tool install "academic-research-kernel==3.2.0"

# Recommended: include deterministic digital PDF parsing (pypdf==7.0.0, fonttools==4.65.0)
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor
```

| Dependency group | Packages & purpose |
| --- | --- |
| Base install | `jsonschema>=4.23,<5`, `numpy>=1.26,<3`, `scipy>=1.11,<2`, `statsmodels>=0.14,<0.16`. Statistical and schema dependencies load on demand; core SQLite operations, CLI dispatch, and the MCP handshake use the standard library. |
| `[research]` | `pypdf==7.0.0` and `fonttools==4.65.0` for isolated subprocess PDF text, `/Info`, and XMP stream extraction. |
| `[qa]` | `pytest>=8,<10`, `build>=1.2,<2`, `twine>=6,<7`, `pyyaml>=6,<7`, and `tomli>=2,<3; python_version < '3.11'` for test suites, strict wheel/sdist metadata checks, and skill frontmatter validation. |

> **Runtime wheel vs. source distribution**: The wheel ships `academic_research_kernel/`, including 26 JSON Schema resources and seven portable skills, plus distribution metadata. The `sdist` includes `src/academic_research_kernel/`, the top-level `schemas/` and `skills/` mirrors, `examples/`, `tests/`, both READMEs, bilingual pages under `docs/`, architecture diagrams (`docs/assets/architecture*.svg`), and license and provenance files. It also includes benchmark runners in `tools/benchmarks/` and benchmark receipts in `docs/benchmarks/`; neither directory is in the runtime wheel.
>
> The unpacked `sdist` supports package tests, schema-mirror and README asset/link checks, benchmark checks whose inputs ship in the archive, and `--package-acceptance` against a built wheel and a wheel rebuilt from the `sdist`. The `sdist` does not include `.github/workflows/`, so assertions that depend on those workflow files are not exercised there.

---

## Deterministic Build & Release Gate (`academic_research_kernel.release_gate`)

Run these commands from the release Git checkout, as in the `distribution-build` job of `.github/workflows/qa.yml`. The release gate is implemented in `src/academic_research_kernel/release_gate.py`. Its TOML checks use `tomllib` on Python `3.11+` or `tomli` on Python `3.10`.

```bash
# 1. Lock check & build sdist + wheel
uv lock --check
export SOURCE_DATE_EPOCH="$(git show -s --format=%ct HEAD)"
uv build --no-create-gitignore

# 2. Check distribution metadata and README rendering via the frozen QA environment
uv run --frozen --extra qa --no-editable python -m twine check --strict dist/*

# 3. Out-of-tree isolated venv install + doctor + skill export + real stdio MCP JSON-RPC round-trip
PYTHONPATH=src python -m academic_research_kernel.release_gate --package-acceptance --dist dist
```

Manually dispatch `.github/workflows/publish-pypi.yml` from `main` with the exact `version` and annotated `tag`. The workflow runs four verification stages:
1. **`--validate-target`**: Confirms `vX.Y.Z` is an annotated Git tag whose commit is an ancestor of `origin/main` and whose `src/academic_research_kernel/_version.py` matches the requested version.
2. **Release bundle & PyPI upload planning**: Checks the tagged checkout’s license and preserved-file hashes against `SLL-APPLICATION.json`. Verifies `release-manifest.json`, `SHA256SUMS`, `server.json`, and both distributions, including required `sdist` files such as `uv.lock`, `requirements-qa.txt`, and `CHANGELOG.md`. Each archive inspection scans and hashes the same bytes and redacts sensitive details in hygiene errors. The PyPI JSON API is used to plan uploads only for missing files; matching hashes and sizes are skipped, and conflicts abort.
3. **`twine check --strict` + `--package-acceptance`**: Checks the metadata and long description with Twine. The gate compares the `sdist` file set and bytes with the `pyproject.toml` inclusion list and source checkout, checks the `skills/` mirror, and checks each wheel against the package source. For the original and `sdist`-rebuilt wheels it verifies `RECORD` coverage, SHA-256 digests and sizes, and both `entry_points.txt` console scripts. It then installs them in the out-of-tree `isolated-venv-wheel` and `isolated-venv-sdist` environments and runs `doctor`, skill export, and real stdio JSON-RPC through both `academic-research-kernel mcp` and `academic-research-kernel-mcp`. Both MCP paths verify 24 tools via `tools/list` and exercise `tools/call` before any missing files are uploaded via Trusted Publishing (`OIDC`).
4. **`--distribution-smoke`**: After verifying that both public PyPI files match the release, the workflow runs the smoke checks for the pinned version via `uvx --no-cache`. The gate runs the subprocesses in a temporary directory and removes `PYTHONPATH`, `PYTHONHOME`, and `VIRTUAL_ENV` from their environment.

---

## Migrating portable JSON from v3.1.0 to v3.2.0

A valid single v3.1.0 claim–evidence graph (CEG) or Research Decision Log normally round-trips through an empty v3.2.0 database without changing its digest. One legacy writer defect requires explicit migration: when a decision cited a `negative_result`, v3.1.0 wrote `basis_kind="decision"` even though the target had `entry_kind="negative_result"`. Raw JSON validation and import reject this mismatch.

If the original SQLite database is available, open it read-only with v3.2.0 and re-export the Research Decision Log. If only the JSON survives, retain the original and call `academic_research_kernel.interop.normalize_historical_export(original)`. For this defect the function returns a separate `document` with the corrected basis kind, a recomputed `ledger_digest`, and its corresponding `ledger_id`. Import that document and retain the envelope: `source_ledger_digest` (`previous_digest`) identifies the unchanged source; `ledger_digest` (`normalized_digest`) identifies the repaired copy.

A digestless v3.1.0 CEG and a Research Decision Log that names the same `artifact_id` cannot be merged on the ID alone: the importer rejects the second document with `undetermined artifact revision` rather than assuming both refer to the same payload.

To merge across formats, open the original v3.1.0 SQLite database read-only with v3.2.0 (`ResearchStateDB(path, readonly=True)`). Re-export both documents with `export_ceg_dict()` and `export_decision_ledger_dict()`, then import the digest-bearing pair into the destination database in either order.

## `v2.4.2 -> v3.0.0` Breaking Changes, Compatibility Adapters & Retired Interfaces

| Area | `v2.4.2` Legacy Surface | `v3.0.0` Behavior & Migration Contract |
| --- | --- | --- |
| Package & MCP server | `python scripts/mcp_server.py` (18 tools) | `academic-research-kernel mcp` (24 tools: all 18 legacy tool names preserved + 6 new tools). The standalone `academic-research-kernel-mcp` entry point was added in `v3.2.0`. |
| Statistical recompute & table forensics | `target_power`, `sample_ratio`, `p_value_decimals`, `required-sample-size`; flat `partition_*` / `ablation_*` / `bandwidth_*` fields inside `academic_recompute_statistics` | `academic_recompute_statistics` preserves `target_power`, `sample_ratio`, `p_value_decimals`, `required-sample-size`, and emits both `required_sample_size` and legacy alias `required_n`. Table-forensics parameters (`partition`, `ablation_matrix`, `storage_bandwidth`) are separated into the dedicated `academic_table_forensics` tool. |
| Table rendering | `receipt-to-latex` JSON wrapper | By default, `receipt-to-latex` emits legacy JSON (`{status, source_sha256, row_count, col_count, latex}`) and `generate-table` emits raw booktabs TeX. Both accept `--format {auto,json,tex}`. |
| Pre-submission lint | `hits` list on return dict | Returns both `findings` (canonical) and `hits` (legacy alias). |
| State persistence & legacy envelopes | Multi-file JSON snapshots (`--state watch.json`, `artifact-envelope-1.0`, `receipt_payload`, inline `graph`/`ledger` trace) | Primary store is transactional SQLite `STRICT + WAL` (`--state-db`, `user_version = 4`, auto-migrating `v3 -> v4`). Compatibility adapters remain active on `research_artifact_validate` (`envelope`), `research_artifact_ingest` (`envelope` + `dry_run`), `research_receipt_verify` (`receipt_ref` + `receipt_payload` / `content_payloads`), `claim_evidence_trace` (`graph`), and `decision_trace` (`ledger`). Import legacy JSON watch state once via `--import-legacy-json`. |
| Inline cross-review replies | Unbound plain-string `challenge_replies` | `academic_cross_review` (`deliberate_inline`) requires two-step SHA-bound reply envelopes: `{cid: {"text": "...", "bundle_sha256": "<64-hex>"}}` matching `challenge_plan[*].bundle_sha256`, where `text` is a strict line-anchored verdict document (optional `# Review` header plus one single-line verdict per `Proposal-N`); plain-string replies or any non-verdict/fenced/quoted/conflicting lines reject the reply fail-closed. |
| Compute probe & backend admission | Multi-file `scripts/scfabric/*` | Consolidated into `compute-probe --receipt [--measure-candidates]` and `academic_scfabric_hardware_probe` (`measure_candidates=true` runs paired numerical parity + material-gain admission; unmeasured external candidates are always marked `REFERENCE` / `unverified_external_candidate`). |
