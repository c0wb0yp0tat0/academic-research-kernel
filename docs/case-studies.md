# Empirical Case Studies & Reproducible Benchmarks (`v3.2.0`)

[Home (`README.md`)](../README.md) · [简体中文](case-studies.zh-CN.md) · [Interactive Portal (`index.html`)](index.html) · [Quick Start](getting-started.md) · [Kernel Architecture](kernel-architecture.md) · [Distribution & Release](distribution-release.md)

This page documents four real-world evaluations run with `academic-research-kernel`, separating **deterministic kernel measurements**, **companion formalization audits**, and **methodological boundaries**—including negative ablation findings that shaped `v3.1.0` and `v3.2.0`.

---

## Summary Across All Four Empirical Evaluations

| Case Study | Corpus & Denominator | Key Deterministic & Audit Findings | Methodological Scope & Receipt |
| :--- | :--- | :--- | :--- |
| **1. `openai/math` AI Manuscript Audit** | `721` `.tex` manuscripts (`373` result families, `~2.77M` TeX lines, `7,942` bibliography entries) | Kernel linter + bundle resolver flag `645` uncited bibliography entries (`UNCITED_BIBLIOGRAPHY_ENTRY`) across `141` papers (`19.6%`) and `342` unresolved TeX refs (`UNRESOLVED_REFERENCE`) across `9` papers (`86.1 s` total scan); companion corpus scripts identify `448` manuscripts with unanchored strong claims in their abstracts (`62.1%`) and `387` papers (`53.7%`) forming `593` internal companion-preprint citation edges | Shipped TeX/BibTeX deterministic linting paired with external corpus dependency & Lean-scope analysis (reported external corpus results; source data and sweep scripts are not bundled) |
| **2. Seven-Snapshot OpenReview Forensics (`2025–2027`)** | `83,364` primary-cohort papers (`88,727` full-mirror unique, `81,018` scored) and `276,114` official reviews across `4` AI conference series (`7` snapshots; includes the full available public mirrors for `NeurIPS 2026` and `COLM 2026`) | `NeurIPS 2026` (`9,390` full-mirror papers across `6` cohorts, `29,480` total reviews; `7,897` scored main-track accepted) has a main-track median review length of `494` words (`+27.0%` vs `2025`) and unanimity of `22.43%` vs `17.30%` `i.i.d.` baseline (`+5.13 pp`); `ICLR 2027` (`40,777` scored) reaches `25.92%` vs `13.84%` `i.i.d.` baseline; `ICLR 2026` topic-term prevalence ranges from `48.2%` (Oral) to `63.6%` (Desk Reject) | Descriptive cohort statistics; unanimity and keyword hits are structural signals, not direct AI-reviewer or defect rates ([peer-review-forensics-2025-2027-v2.json](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/peer-review-forensics-2025-2027-v2.json); earlier 5-snapshot baseline preserved in `v1.json`) |
| **3. 30-Case Offline Ground-Truth Suite** | `16` frozen-snapshot DOI/retraction cases + `12` published Nuijten/Bakker statistical cases + `2` partition/gate cases | Bibliographic/retraction: `TP=10, TN=6, FP=0, FN=0`; Statistical/gate: `TP=8, TN=5, FP=1, FN=0`; Combined: `TP=18, TN=11, FP=1, FN=0` | Discloses the single point-statistic rounding `FP` on `t(15)=2.3, p=.033` (`S14`); `--offline` compares substantive rows against the frozen `v3.0.0` receipt ([real-world-audit-benchmark-v1.json](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/real-world-audit-benchmark-v1.json)) |
| **4. 60-Paper (`120`-Claim) 4-Arm Controlled Ablation** | `60` external papers (`120` paired claims across `4` strata, `240` first-attempt paper-by-arm units; external results, no primary receipt bundled) | Stateless ARK tools (`Arm-C`) eliminated statistical false negatives in `S1` (`29/30`, `0` missed defects), whereas full `v3.0.0` hard-gate `Arm-D` (`111/120`, `92.50%`) did not beat free-text QA (`116/120`, `96.67%`) on 2-claim short packets | Surfaced heuristic-vs-hard-gate deadlocks (`0.60` bag-of-words overlap blocking valid title-tampering refutations), driving `v3.1+` three-valued `"uncheckable"` comparators on high-overlap non-exact titles (word Jaccard `>= 0.85`) |

---

## Case Study 1: Scale-Auditing `721` AI-Generated Mathematical Manuscripts (`openai/math`)

When public repositories release hundreds of AI-generated `.tex` manuscripts simultaneously, manual readers cannot inspect million-line multi-file TeX trees, internal preprint dependency chains, and formalization claims by hand. Running `academic-research-kernel`'s multi-file bundle resolver (`research prepare`) and pre-submission linter (`lint-submission --check-academic-style`) across all **`721` LaTeX manuscripts** (`~2.77M` lines of TeX, `95.8%` structured via nested `\input{sections/...}`, completed in **`86.1 s`** with zero false alarms on benign `microtype[final]` options or virtual `glyphtounicode` inputs), alongside companion repository-level graph and Lean-manifest scripts (not bundled in the wheel), yielded the following reported measurements. The corpus, run logs and source data behind these external results are not included in the benchmark receipts:

### 1.1 Deterministic Manuscript, Bibliography & Internal Dependency Forensics

1. **Uncited bibliography entries (`UNCITED_BIBLIOGRAPHY_ENTRY` — shipped kernel linter)**: Across `7,942` `.bib` and `\bibitem` definitions, `lint-submission --check-academic-style` deterministically flagged **`141` manuscripts (`19.6%`)** listing **`645` bibliography entries never cited anywhere in the body text** (even after resolving `natbib`/`biblatex` multi-cite groups, nested option-note citations, and transitive `crossref`/`xdata` closures). Separately, `226` manuscripts (`31.3%`) shipped hardcoded `\bibitem` blocks without a `.bib` database. *(Note on precision: `UNCITED_BIBLIOGRAPHY_ENTRY` proves a listed reference is unused in the manuscript text; verifying whether an external DOI itself exists or is retracted is a separate step via `verify-work`.)*
2. **Dangling cross-file labels and missing figure assets (`UNRESOLVED_REFERENCE`, `MISSING_INCLUDE` — shipped kernel linter & `research prepare`)**: Multi-file `\input` traversal caught **`342` unresolved `\ref` / `\cref` targets (`UNRESOLVED_REFERENCE`) across `9` manuscripts** (peaking at `173` missing labels in a single algebraic topology manuscript, `Finite-generation-for-the-Kn-local-sphere`) plus missing TikZ source inclusions (`MISSING_INCLUDE` on `\input{figures/schur-paths.tikz}` and `attachment-square.tikz`, also recorded under `manifest.json` `failures` by `research prepare`) omitted from the repository tree.
3. **Unanchored headline claims and companion-preprint domino chains (companion corpus-analysis script)**: While the shipped linter emits `OVERCLAIM_PHRASING` and `MISSING_REQUIRED_SECTION` (`0/721` manuscripts included a dedicated limitations section), a companion abstract-theorem anchor and citation-graph pass across the `721`-paper tree identified **`448` manuscripts (`62.1%`)** whose abstracts asserted `We prove` or `We resolve` without an explicit `\ref` anchor to a numbered body theorem. Furthermore, **`387` manuscripts (`53.7%`)** cited unrefereed companion manuscripts from the same batch, forming **`593` internal dependency edges** (`373` result families split into `205` single-paper families and `168` multi-paper families totaling `516` papers, up to `14` companion papers in a single algebraic geometry cluster). When a sign error in Proposition 3.1 of an 8-dimensional abelian-variety manuscript was identified by mathematicians (self-intersection trace summing to $-2m$ instead of $0$ due to incompatible sign conventions), `2` downstream K3-surface Hodge-conjecture manuscripts that depended directly on that unformalized companion construction collapsed along the citation chain and were withdrawn together.

### 1.2 Formalization-Scope Alignment & Documented Proof Gaps

Pairing repository manifest checks (`lean/formalization.yaml` and `lean/docs/*.md`) with external line-by-line formalization audits (`mathvet`, `cert-machine`) and mathematical review records highlights why headline verification percentages require claim-level provenance:

- **Paper-level vs. family-level formalization coverage**: While top-level summaries advertised roughly `42%` formalized headline results across result families, `lean/formalization.yaml` mapped main-result formalizations to **`175` distinct manuscripts out of `721` (`24.3%`)**, with uneven disciplinary coverage (`1/26` in topology, `3/29` in PDEs, `12/105` in probability/statistical mechanics).
- **Statement narrowing between TeX theorems and Lean code**: Among `245` result families carrying `lean/docs/*.md` scope notes, deterministic text screening flagged **`46` families** explicitly noting core clauses as `not included` or `outside this statement` (consistent with `cert-machine`'s independent classification of `127/242` exact title/abstract matches, `100` narrowed scopes, and `15` auxiliary-lemma or mismatched targets).
  - *Representative statement gap (Family `378`, Exponential Time Hypothesis)*: Manuscript Theorem 1.1 claimed an exponent of $O_k(n\log\log n/\sqrt{\log n})$, whereas the accompanying public Lean theorem proved the weaker $(\log\log n)^2$ numerator factor.
  - *Representative vacuous-target gap (Family `195`, Small Cohen–Macaulay Modules)*: The manuscript claimed a 3-dimensional complete local integrally closed domain without small Cohen–Macaulay modules, whereas the Lean statement omitted the non-existence of small CM modules—leaving the formal statement trivially satisfiable by $\mathbb{C}[[x,y,z]]$.
- **Symbolic & deductive fault classes recorded in targeted audits**: Targeted manuscript inspections alongside the static sweep documented four recurring proof-gap patterns in unformalized derivations: inequality-bound direction reversal (`IMO25_P6`), omitted term-count multiplication on constants pulled outside summations (`erdos-1051`), reducing infinite verification obligations to finite steps (`erdos-397`), and circular invocation of unproved lemmas (`erdos-897`).

### 1.3 Reproducing Multi-File TeX & Citation Audits Locally

```bash
# 1. Expand a multi-file TeX bundle from main.tex and inspect missing includes
academic-research-kernel research prepare ./manuscript-dir/main.tex --project ./ark-audit-state

# 2. Run shipped pre-submission & academic-style forensics (UNCITED_BIBLIOGRAPHY_ENTRY, UNRESOLVED_REFERENCE, MISSING_INCLUDE, OVERCLAIM_PHRASING)
academic-research-kernel lint-submission ./manuscript-dir/main.tex \
  --venue neurips --phase submission --check-academic-style

# 3. Verify external DOI metadata with Crossref and OpenAlex (--live); query Crossref update/retraction notices separately (--check-updates)
academic-research-kernel verify-work "10.1038/s41586-020-2801-z" --live
academic-research-kernel verify-work "10.1038/s41586-020-2801-z" --check-updates
```

---

## Case Study 2: Seven Public OpenReview Snapshots & Six Cohorts in the `NeurIPS 2026` Public Mirror (`2025–2027`)

From the repository root, run `python tools/benchmarks/run_peer_review_and_incidence_benchmarks.py --mirror-dir <dir>` with the pinned mirrors in place of `<dir>` to rebuild and overwrite the v2 receipt. Run `python tools/benchmarks/run_peer_review_and_incidence_benchmarks.py --verify-receipts` without a mirror directory to verify the frozen v1, v2, and incidence receipts offline. The `papercopilot/paperlists` pins are `main@50246193d6c542a110ea0e681d51fc5823277f7c` for `ICLR 2026`, `ICLR 2027`, `ICML 2026`, `NeurIPS 2025`, and `COLM 2025`, and `data@df0e4f2ffd81a8c4df478628ddbf9af2152c8d26` for `NeurIPS 2026` and `COLM 2026`. The [v2 receipt](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/peer-review-forensics-2025-2027-v2.json) records **`83,364` unique primary-cohort submissions**, of which `81,018` had scores, and **`276,114` positive official review scores**; the full mirrors contain `88,727` deduplicated submissions. The [v1 receipt](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/peer-review-forensics-2025-2027-v1.json) preserves the earlier 5-snapshot baseline.

| Snapshot & Primary Comparable Cohort | Scored Papers ($N$) | Official Reviews (Mean / Paper) | Mean of Paper-Level Scores & Scale | Median Words (`conf=2` vs `conf=4`) | Unanimous Rate Among Multi-Review Papers (`i.i.d.` Baseline; Excess) |
| :--- | ---: | ---: | :--- | :--- | ---: |
| **ICLR 2026** (public main track; `19,814` primary / `22,748` full mirror; `1,318` non-positive ratings across `1,095` submissions excluded) | 19,454 | 74,540 (`3.83`) | `4.26` (`2,4,6,8,10`) | `391` (`328` vs `409`) | **8.13%** (`1,578/19,412`; base `5.07%`; `+3.06 pp`) |
| **ICLR 2027** (post-rebuttal public snapshot; `42,762` total) | 40,777 | 126,407 (`3.10`) | `2.22` (`1–4` int) | `429` (`406` vs `450`) | **25.92%** (`10,571/40,777`; base `13.84%`; `+12.08 pp`) |
| **ICML 2026** (`main` accepted public; `6,341` total) | 6,341 | 24,378 (`3.84`) | `4.15` (`1–6` int rec.) | `345` (`298` vs `364`) | **16.53%** (`1,048/6,341`; base `12.35%`; `+4.18 pp`) |
| **NeurIPS 2025** (`main` accepted; `5,275` of `6,212` full mirror) | 5,275 | 21,301 (`4.04`) | `4.34` (`1–6` int rating) | `389` (`330.5` vs `409.5`) | **14.01%** (`739/5,275`; base `8.97%`; `+5.04 pp`) |
| **NeurIPS 2026** (`main` accepted; `7,898` of `9,390` full mirror) | 7,897 | 24,709 (`3.13`) | `4.22` (`1–6` int rating) | **`494`** (`414` vs `525`) | **22.43%** (`1,771/7,897`; base `17.30%`; `+5.13 pp`) |
| **COLM 2025** (`main` Poster accepted; `418` total) | 418 | 1,586 (`3.79`) | `6.50` (`1–10` int rating) | `—` (absent in mirror) | **7.89%** (`33/418`; base `5.46%`; `+2.43 pp`) |
| **COLM 2026** (`main` accepted; `856` total, `2.05x` `2025`) | 856 | 3,193 (`3.73`) | `6.27` (`1–10` int rating) | `408` (`350` vs `425`) | **9.81%** (`84/856`; base `6.80%`; `+3.01 pp`) |

### 2.1 `NeurIPS 2026` Public Mirror: Multi-Track Partition Conservation (`9,390` Submissions, `29,480` Reviews)

The public mirror `nips/nips2026.json` spans the Main track, Evaluations & Datasets, and Position, with accepted papers and public rejections or desk rejections. This is the full pinned public mirror, not all conference submissions or a representative sample of rejections. The partition is `7,898 + 971 + 137 + 294 + 58 + 32 == 9,390`, including `9,388` scored papers and `29,480` official reviews with positive scores. Only `2` accepted entries lack public scores: `1VKGfiEOgk` in Main and `cbbBD5fxYU` in Evaluations & Datasets. Position scores use `agreement` on a `1–5` integer scale rather than `rating` on a `1–6` scale. The benchmark runner `run_peer_review_and_incidence_benchmarks.py` constructs the `6` mutually exclusive cohorts in `neurips_2026_full_cohort_audit` using scoring helpers from `openreview_audit.py`.

| `NeurIPS 2026` Cohort (`df0e4f2ffd`) | Papers (Scored) | Official Reviews (Mean / Paper) | Score Field & Scale | Mean of Paper-Level Scores | Median Words (`conf=2` vs `conf=4`) | Unanimous Rate Among Multi-Review Papers (`i.i.d.` Baseline; Excess) |
| :--- | ---: | ---: | :--- | ---: | :--- | ---: |
| **Main Track — Accepted** (`Poster` / `Oral` / `Spotlight`) | 7,898 (`7,897`) | 24,709 (`3.13`) | `rating` (`1–6`) | `4.22` | `494` (`414` vs `525`) | **22.43%** (`1,771/7,897`; base `17.30%`; `+5.13 pp`) |
| **Evaluations & Datasets — Accepted** | 971 (`970`) | 3,022 (`3.12`) | `rating` (`1–6`) | `4.38` | `507` (`409` vs `533`) | **18.87%** (`183/970`; base `18.03%`; `+0.84 pp`) |
| **Position Track — Accepted** | 137 (`137`) | 518 (`3.78`) | `agreement` (`1–5`) | `3.80` | `472.5` (`398` vs `494.5`) | **16.06%** (`22/137`; base `13.08%`; `+2.98 pp`) |
| **Main Track — Public Opt-In Rejected** | 294 (`294`) | 927 (`3.15`) | `rating` (`1–6`) | `3.56` | `503` (`409` vs `538`) | **19.05%** (`56/294`; base `7.26%`; **`+11.79 pp`**) |
| **Evaluations & Datasets — Public Rejected / Desk-Rejected** | 58 (`58`) | 184 (`3.17`) | `rating` (`1–6`) | `3.65` | `513.5` (`440` vs `553`) | **15.52%** (`9/58`; base `9.00%`; `+6.52 pp`) |
| **Position Track — Public Opt-In Rejected** | 32 (`32`) | 120 (`3.75`) | `agreement` (`1–5`) | `3.57` | `490.5` (`325` vs `524`) | **6.25%** (`2/32`; base `7.54%`; `-1.29 pp`) |

- **`NeurIPS 2025 → 2026` main-track comparison**: The public accepted cohort grew from `5,275` to `7,898` papers, up `+49.7%`, while reviews per scored paper fell from `4.04` to `3.13`. Observed unanimity rose from `14.01%` to `22.43%`; the empirical-marginal i.i.d. baseline, weighted by the actual distribution of panel sizes, rose from `8.97%` to `17.30%`. The corresponding excess was `+5.04` and `+5.13` percentage points. Median review length rose from `389` to `494` words, up `+27.0%`. For opted-in public main-track rejections, the snapshot shows `19.05%` observed unanimity against a `7.26%` baseline, an excess of `+11.79` percentage points. This single snapshot cannot establish when or why reviewers gave identical scores.
- **`ICLR 2027` rebuttal-window and post-rebuttal snapshots**: Both snapshots use a `1–4` scale; the averages are `3.10` and `3.10` reviews per scored paper at the displayed precision. From v1 to v2, the mean of paper-level scores rose from `2.06` to `2.22`; the share of scores at `2` fell from `72,448/126,369` or `57.33%` to `60,004/126,407` or `47.47%`. Observed unanimity and the corresponding i.i.d. baseline were `23.90%` and `19.80%` in v1, an excess of `+4.10` percentage points; in v2 they were `25.92%` and `13.84%`, an excess of `+12.08` points. The excess increased by `+7.98` points. These are aggregate changes between snapshots, not a paired analysis of the same reviews; they do not identify individual score revisions or a causal effect of rebuttal or discussion. The rates do not directly estimate AI reviewing or collusion.
- **Decision-tier topic screening (`ICLR 2026`)**: In the separate incidence corpus of `19,473` joined scored papers and `75,769` official reviews ([`iclr2026-openreview-incidence-receipt.json`](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/iclr2026-openreview-incidence-receipt.json)), polarity-blind regex screening across `5` review-topic families over `Weaknesses` and `Questions` matches **`48.2%`** of Oral (`108/224`), **`54.0%`** of Poster (`2,772/5,134`), **`59.8%`** of Rejected (`5,057/8,453`), **`62.6%`** of Withdrawn (`3,117/4,980`), and **`63.6%`** of Desk-Rejected (`434/682`) submissions (`59.0%` overall; `11,488/19,473`).

---

## Case Study 3: 30-Case Offline Bibliographic, Retraction & Statistical Regression Suite

[`docs/benchmarks/real-world-audit-benchmark-v1.json`](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/real-world-audit-benchmark-v1.json) freezes `30` curated ground-truth cases (`v3.0.0` receipt envelope) for offline verification from the repository root via `python tools/benchmarks/run_real_world_audit_benchmark.py --offline` (which validates the recorded `content_sha256` and compares all `30` substantive result rows and confusion matrices without overwriting the historical `kernel_version` envelope):

- **Track 1 — Bibliographic & retraction verification (`n = 16`)**: `8` retracted landmark papers, `2` fabricated DOIs, and `6` clean control works over frozen Crossref/OpenAlex responses yield **`TP = 10, TN = 6, FP = 0, FN = 0`** (`100%` precision and recall on the frozen suite).
- **Track 2 — Published statistical errors & repository partition gates (`n = 14`)**: `12` published statistical reporting cases from Nuijten et al. (2016, `PMC5101263`) and Bakker & Wicherts (2011, `PMC3174372`) plus `2` partition/binding gates yield **`TP = 8, TN = 5, FP = 1, FN = 0`**.
- **Disclosed rounding boundary (`S14`)**: For `t(15) = 2.3, p = .033`, the historical benchmark runner checks the reported p-value against a calculation at the printed point statistic. Its `consistent=false` verdict is the suite’s sole false positive and corresponds to `point_consistent=false`. The interval-aware `recompute.check_stat_p_consistency` API returns `point_consistent=false` and `interval_consistent=true` for the same example when given the reported precision: the statistic’s rounding interval `[2.25, 2.35)` allows values compatible with the reported p-value.

---

## Case Study 4: 60-Paper (`120`-Claim) Four-Arm Controlled Ablation & Gate Evolution

Before expanding external LLM benchmark runs, we executed an external 4-arm evaluation study (external evaluation harness, not bundled in the wheel) on **`60` external papers (`120` paired claims across `4` strata; `240` first-attempt paper-by-arm units)** using `gpt-6.2-sol` with independent `gpt-6.2-astra` verification. The counts below are reported by the external evaluation; the primary result rows are not included in the shipped receipts. In particular, the Arm-D claim accuracy cannot be reconstructed from its reported missed defects, false rejections, and completed-paper count alone; the treatment of incomplete or other outputs requires the original scoring records.

| Evaluation Arm | Whole-Paper Exact (`60`) | Claim Accuracy (`120`) | Missed Defects (`45`) | False Rejections (`75`) | Completed Papers |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **Arm-A**: Free-text LLM QA | `56/60` (`93.33%`) | `116/120` (`96.67%`) | `2/45` (`4.44%`) | `2/75` (`2.67%`) | `60/60` |
| **Arm-B**: Native strict JSON Schema | `53/60` (`88.33%`) | `113/120` (`94.17%`) | `2/45` (`4.44%`) | `4/75` (`5.33%`) | `60/60` |
| **Arm-C**: Stateless ARK tools (no DB gate) | `55/60` (`91.67%`) | `115/120` (`95.83%`) | **`1/45` (`2.22%`)** | `3/75` (`4.00%`) | `60/60` |
| **Arm-D**: Full ARK (tools + SQLite hard gate) | `54/60` (`90.00%`) | `111/120` (`92.50%`) | **`1/45` (`2.22%`)** | `2/75` (`2.67%`) | `58/60` |

### Why This Negative Result Improved `v3.1.0` and `v3.2.0`

1. **Where deterministic tools clearly won (`S1` wild statistical errors)**: In the quantitative stratum (`30` claims), `Arm-C` reduced missed statistical defects to **`0`** (`29/30`, outperforming schema-only `Arm-B` at `27/30`), catching mental-arithmetic rationalizations such as `t(1315) = 2.43` paired with `p = 0.146`.
2. **Why `Arm-D` lost `2` papers (`S2` heuristic-vs-hard-gate deadlock)**: On short 2-claim packets, the tested models showed `0` recorded cross-claim confusions. Worse, in `v3.0.0`, bibliographic title matching used a `0.60` bag-of-words overlap heuristic: when a benchmark item swapped one word in a real CVPR title (`Image` $\to$ `Visual`, `8/10 = 0.80 >= 0.60`), the heuristic returned `consistent=True` and the SQLite hard gate repeatedly blocked the model's correct refutation (`58/60` completed).
3. **Title comparison in `v3.1.0`–`v3.2.0`**: In `verify_work.compare_cited_metadata`, a non-exact title with word-token Jaccard `>= 0.85` is marked `"uncheckable"` at the title-field level; one below `0.85` is marked `"mismatch"` when both titles are present. The field’s `match` is `None` or `False` respectively when the sources agree on that classification. High overlap alone does not produce a verified match.
