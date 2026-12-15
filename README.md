# academic-research-kernel (`v3.2.0`)

<!-- mcp-name: io.github.xngg1021/academic-research-kernel -->

[English](README.md) · [简体中文](README.zh-CN.md) · [Interactive Multi-Tab Portal (`docs/index.html`)](docs/index.html) · [Quick Start](docs/getting-started.md) · [Architecture & 24 Tools](docs/kernel-architecture.md) · [Empirical Case Studies](docs/case-studies.md) · [Distribution & Release](docs/distribution-release.md)

**Offline-first deterministic scholarly verification, multi-file LaTeX submission gates, and transactional SQLite evidence state (`CLI` + zero-arg `stdio MCP` + `7` Agent Skills).**

Large language models summarize manuscripts fluently yet fail predictably on exact arithmetic and external ground truth: they repeat miscalculated $p$-values, overlook rounding-impossible percentages, cite retracted or unused bibliography entries, leave author metadata inside double-blind PDFs, and lose track of which source table backs which claim.

`academic-research-kernel` (`3.2.0`) separates semantic reading from deterministic verification. Run it directly from your terminal or wire its zero-argument `academic-research-kernel-mcp` server into any MCP or `SKILL.md` host:

```bash
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel verify-work "10.1038/nature14539" --normalize-only
# -> {"input": "10.1038/nature14539", "type": "doi", "value": "10.1038/nature14539", "canonical": "https://doi.org/10.1038/nature14539"}
```

![Monochrome Architecture of academic-research-kernel v3.2.0](docs/assets/architecture.svg)

---

## Explore by Topic (Multi-Page Documentation Hub)

| Entry Page | What You Will Find Inside |
| :--- | :--- |
| **[Interactive Portal (`docs/index.html`)](docs/index.html)** | Zero-dependency monochrome bilingual portal with `5` interactive tabs, one-click host snippets, a live browser `GRIM` percentage verifier, and a searchable 24-tool catalog. |
| **[Quick Start & `v3.2` Onboarding (`docs/getting-started.md`)](docs/getting-started.md)** | Two-minute setup, what `v3.2.0` simplifies over `v3.1.0`, honest dependency vs. lazy-import breakdown, and ready-to-paste wiring for Claude Code, Codex, Cursor, and Hermes Agent. |
| **[Empirical Case Studies (`docs/case-studies.md`)](docs/case-studies.md)** | Full denominators, commands, and methodological boundaries for **`721` `openai/math` AI manuscripts**, **`276,114` OpenReview positive-score official reviews in the primary cohorts across `7` snapshots**, with all six public `NeurIPS 2026` mirror cohorts also audited separately, the **30-case ground-truth suite**, and the **60-paper 4-arm ablation**. |
| **[Kernel Architecture (`docs/kernel-architecture.md`)](docs/kernel-architecture.md)** | Monochrome layered architecture, the `41`-module / `107`-edge regression-checked lower-triangular DAG, `13` public + `14` import `STRICT` tables, transactional import and its validation boundaries, and all `24` MCP tools. |
| **[Distribution & Release Gate (`docs/distribution-release.md`)](docs/distribution-release.md)** | Wheel/`sdist` packaging layout, portable JSON migration from `v3.1.0`, `v2.x -> v3.0.0+` compatibility adapters, and single-read SHA-256 release verification. |

---

## 1. Two-Minute Quick Start & What `v3.2.0` Simplifies

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then invoke the kernel in Python `3.10`–`3.14` (`PEP 562` lazy top-level exports avoid loading `scipy` and `statsmodels` on package import):

```bash
# Mode A — Direct CLI for researchers & CI scripts (zero API keys required)
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor
academic-research-kernel lint-submission ./manuscript/main.tex --venue iclr --phase submission --check-academic-style

# Mode B — Universal zero-arg stdio MCP server (24 tools; protocol 2024-11-05 through 2026-07-28)
claude mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp
codex mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp

# Mode C — Agent skills (Hermes plugin or standalone portable skill export)
hermes plugins install xngg1021/academic-research-kernel --no-enable && hermes plugins enable academic-skills
academic-research-kernel research skill --output ./audit-paper
```

**Why `v3.2.0` is simpler to onboard than `v3.1.0`** (full table in [`docs/getting-started.md`](docs/getting-started.md)):
- **No hardcoded Python `3.12` pin**: `mcp.json` no longer forces `--python 3.12`; any installed Python `3.10`–`3.14` works immediately.
- **Zero-argument MCP executable & clean Windows/POSIX framing**: `academic-research-kernel-mcp` launches directly without subcommands, handling binary `Content-Length` + `NDJSON` frames across Windows pipes/Winsock and high-descriptor POSIX `poll()`.
- **Zero manual R/LaTeX/DB setup & zero required env vars for daily checks**: `uv`/`pip` installs the four core dependencies (`jsonschema`, `numpy`, `scipy`, `statsmodels`) plus `pypdf==7.0.0` and `fonttools==4.65.0` under `[research]` automatically. Schema and statistical paths load their dependencies on demand; `doctor` also loads `jsonschema`. Set `ARK_EXECUTION_KEY_HEX` to 64 hex characters when issuing or verifying execution-bound receipts in a disk-backed SQLite database.

---

## 2. Empirical Results & Reproducible Receipts at a Glance

Every quantitative claim below is backed by deterministic scripts or SHA-256 receipts (full breakdowns and methodological scope limits in [`docs/case-studies.md`](docs/case-studies.md)):

| Study & Corpus | Deterministic & Audit Measurements | Scope Boundary & Receipt |
| :--- | :--- | :--- |
| **`openai/math` AI Manuscripts** (`721` `.tex` papers, `373` families, `~2.77M` TeX lines) | Kernel `lint-submission` + `research prepare` flag **`645` uncited bibliography entries** (`UNCITED_BIBLIOGRAPHY_ENTRY`) across `141` papers (`19.6%`) and **`342` unresolved TeX `\ref` targets** (`UNRESOLVED_REFERENCE`) across `9` papers (`86.1 s`, `0` false alarms on `microtype[final]`); companion corpus scripts map **`448` unanchored abstract strong claims** (`62.1%`), **`387` papers (`53.7%`)** forming **`593` internal preprint edges** (where one Prop. 3.1 sign error collapsed `2` K3 Hodge papers), and `175/721` (`24.3%`) main-result Lean mappings (`46/245` scope docs marking clauses `not included`) | `UNCITED_BIBLIOGRAPHY_ENTRY` measures unused listed references rather than fabricated DOIs; external corpus sweep scripts & third-party manuscripts are not bundled in the wheel ([details](docs/case-studies.md#case-study-1-scale-auditing-721-ai-generated-mathematical-manuscripts-openaimath)) |
| **Four AI Conference Series, Seven Snapshots (`2025–2027`)** (`83,364` primary-cohort papers / `88,727` full-mirror unique, `276,114` positive-score official reviews in the primary cohorts) | **`NeurIPS 2026`** (`9,390` full-mirror papers across `6` cohorts, `29,480` total reviews). In the main-track accepted cohort (`7,897` scored papers, `3.13` reviews per scored paper), median review length was **`494` words** versus `389` in `2025` (`+27.0%`); unanimity was **`22.43%`** versus the **`17.30%`** `i.i.d.` baseline (`+5.13 pp`, close to `2025`'s `+5.04 pp`). The `Position` track was audited separately on its `1–5` `agreement` scale; **`ICLR 2027`** (`40,777` scored, `1–4` scale) reaches **`25.92%`** unanimity vs. **`13.84%`** `i.i.d.` baseline; in the separate `ICLR 2026` incidence receipt, topic-term mentions were **`48.2%`** for Oral and **`63.6%`** for Desk Reject | Descriptive cohort baselines; unanimity and topic mentions are structural signals, not AI-reviewer or defect rates ([v2 receipt JSON](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/peer-review-forensics-2025-2027-v2.json)) |
| **30-Case Offline Ground-Truth Suite** (`16` DOI/retraction + `14` Nuijten/Bakker & gate cases) | Bibliographic/retraction: **`TP=10, TN=6, FP=0, FN=0`**; Statistical/gate: **`TP=8, TN=5, FP=1, FN=0`** (**`TP=18, TN=11, FP=1, FN=0`** overall) | Discloses the frozen runner’s single false positive under point-statistic recomputation with a one-decimal reported test statistic on `t(15)=2.3, p=.033` (`S14`); `--offline` verifies substantive parity against the frozen `v3.0.0` receipt ([receipt JSON](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/real-world-audit-benchmark-v1.json)) |
| **60-Paper (`120`-Claim) 4-Arm Ablation** (external evaluation harness; `gpt-6.2-sol` + `gpt-6.2-astra` audit) | Stateless tools (`Arm-C`) cut missed statistical defects in `S1` to **`0`** (`29/30`), while `v3.0.0` hard-gated `Arm-D` (`111/120`, `58/60` completed) exposed a `0.60` title-overlap heuristic collision against free-text QA (`116/120`) | Drove `v3.1.0+` three-valued `"uncheckable"` matching on high-overlap non-exact titles (word Jaccard `>= 0.85`) so hard SQLite blocks guard only exact invariants ([details](docs/case-studies.md#case-study-4-60-paper-120-claim-four-arm-controlled-ablation--gate-evolution)) |

---

## 3. Seven Workflow Skills & Task Routing

Consolidated since `3.0.0` from `14` legacy scripts into **seven task-oriented skills**:

| Skill Directory | Concrete Task & Scope Boundary | Key CLI Commands & MCP Tools |
| :--- | :--- | :--- |
| [`skills/audit-paper`](skills/audit-paper/SKILL.md) | Check statistics, tables, source locators, and reproducibility checklists in an external/paired paper. Table forensics also checks storage and bandwidth bounds. | `research`, `table-forensics`, `repro-checklist`, `ledger`, `academic_recompute_statistics`, `academic_table_forensics` |
| [`skills/verify-citations`](skills/verify-citations/SKILL.md) | Verify DOIs/metadata, track Crossref/OpenAlex retractions in SQLite, merge corpora, and locate legal OA PDFs | `verify-work`, `retraction-watch`, `literature-watch`, `collect-corpus`, `locate-oa` |
| [`skills/audit-peer-review`](skills/audit-peer-review/SKILL.md) | Analyze offline OpenReview score/length/unanimity distributions and companion GitHub repositories | `openreview-audit`, `repo-forensics --github-repo`, `academic_openreview_audit` |
| [`skills/meta-analysis`](skills/meta-analysis/SKILL.md) | Pool fixed/random effects (`DL`), run subgroup $Q_{\text{between}}$ & WLS meta-regression, Egger, and trim-and-fill | `meta-analyze`, `bibliography`, `academic_meta_analyze` |
| [`skills/check-submission`](skills/check-submission/SKILL.md) | Gate **your own draft**: multi-file LaTeX, venue limits, double-blind PDF/source anonymity, `CEG` anchors, and `booktabs` tables | `lint-submission`, `sanitize-submission`, `generate-table`, `check-venue` |
| [`skills/cross-review`](skills/cross-review/SKILL.md) | Coordinate live multi-model blind review, anonymous `Proposal-N` challenge, and SHA-bound synthesis | `cross-review`, `academic_cross_review` |
| [`skills/compute-math`](skills/compute-math/SKILL.md) | Probe CPU/GPU/BLAS environments, emit schema-validated `ComputeReceipt`, and route scientific tasks | `compute-probe`, `academic_scfabric_hardware_probe` |

---

## 4. Core End-to-End Commands & Local QA Gate

Replace the example input paths with your files. `sanitize-submission` reports identity leaks; it does not rewrite the submission. The `retraction-watch --live` example makes network requests.

```bash
# Audit an external paper & track retractions in transactional SQLite STRICT + WAL state
academic-research-kernel research prepare ./paper.pdf --project ./paper-state
academic-research-kernel table-forensics --input ./table-spec.json
academic-research-kernel retraction-watch --dois "10.1038/nature14539" --state-db ./watch.sqlite3 --live

# Scan your own submission for identity leaks, then lint LaTeX and the compiled PDF
academic-research-kernel sanitize-submission ./submission-dir --forbidden-token "Alice Smith"
academic-research-kernel lint-submission ./submission-dir/main.tex \
  --venue iclr --phase submission --pdf ./submission-dir/main.pdf \
  --ceg ./ceg.json --require-ceg-binding --check-academic-style
```

From a development checkout, run the local regression suite and package acceptance gate. The latter checks the built wheel and a wheel rebuilt from the source archive in separate virtual environments:

```bash
uv lock --check
uv run --frozen --extra qa --extra research pytest -q tests
uv build --no-create-gitignore
uv run --frozen --extra qa --no-editable python -m twine check --strict dist/*
uv run --frozen --extra qa --extra research python -m academic_research_kernel.release_gate --package-acceptance --dist dist
```

---

## 5. Author & License

Author: Junfu Shi (SJF, `xngg1021`). Covered material in this repository is licensed under the **Source Lineage License 1.0** (`LicenseRef-Source-Lineage-1.0`) within the scope stated in [LICENSE-APPLICATION.md](LICENSE-APPLICATION.md); provenance and preserved-MIT upstream boundaries (`SLL-APPLICATION.json`) are documented in [SOURCE-LINEAGE.md](SOURCE-LINEAGE.md), [LICENSE-HISTORY.md](LICENSE-HISTORY.md), and [REPOSITORY-IDENTITY.md](REPOSITORY-IDENTITY.md). SLL 1.0 permits free academic and commercial use, modification, redistribution, and proprietary extensions provided required license and lineage notices are preserved; installing via `pip`/`uv` or invoking the CLI/MCP server locally or as a network service without distributing covered copies creates no attribution or open-sourcing obligation on your own repository; when distributing unmodified or modified covered material, Sections 3.2, 4, 5.1, and 6 of [LICENSE](LICENSE) require identifying continued SLL 1.0 application, accompanying the copy with an unmodified copy of [LICENSE](LICENSE), retaining supplied copyright/license notices, warranty/liability disclaimers, and relevant Source Lineage Information (see [LICENSE-APPLICATION.md](LICENSE-APPLICATION.md) and [SOURCE-LINEAGE.md](SOURCE-LINEAGE.md)), and accurately indicating modifications while retaining supplied indications of prior modification; additional terms on larger works may not restrict or override upstream rights under SLL 1.0, and distribution may not misrepresent lineage or imply endorsement or official status (this summary is non-normative; third-party files such as [tests/upstream/LICENSE](tests/upstream/LICENSE) remain under their original licenses).
