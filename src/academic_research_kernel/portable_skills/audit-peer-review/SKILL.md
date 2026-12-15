---
name: audit-peer-review
description: "Audit OpenReview scores, reviews, and companion repos."
version: 3.2.0
author: Junfu Shi (SJF, xngg1021)
license: LicenseRef-Source-Lineage-1.0
platforms: [linux, macos, windows]
tags: [research, openreview, peer-review, iclr, neurips, icml, repo-forensics]
metadata:
  author: "Junfu Shi (SJF, xngg1021)"
  version: "3.2.0"
  platforms: "linux, macos, windows"
  tags: "research, openreview, peer-review, iclr, neurips, icml, repo-forensics"
  related_skills: "audit-paper, verify-citations, cross-review"
---

# Audit Peer Review (`audit-peer-review`)

Analyze published OpenReview score/word-count/unanimity distributions, inspect single-forum official reviews vs. meta-reviews, and inventory companion code repositories via `academic-research-kernel` (`3.2.0`); outputs descriptive snapshot statistics and screening cues rather than adjudicating review fairness or AI authorship.

## When to Use

- Use `--venue-summary` on offline OpenReview mirrors (`ICLR`, `ICML`, `NeurIPS`, `COLM`) for score distributions (histograms and medians), unanimous identical-score rates, confidence-stratified review word-count medians, and zero-discussion rates. The benchmark runner `tools/benchmarks/run_peer_review_and_incidence_benchmarks.py` computes paper-mean quantiles and empirical unanimity baselines from the observed score frequencies.
- Auditing a specific OpenReview forum (`--forum-id` with `--mirror-json` or `--input-json`), distinguishing official decision notes from Area Chair meta-reviews without hitting live `openreview.net` Cloudflare `403` blocks.
- Inspecting a paper's companion code repository locally, from a saved tree JSON, or directly on GitHub (`--github-repo owner/repo`) to separate first-party core Python from vendored third-party code and tests.

## Quick CLI Commands

```bash
# 1. Venue-wide statistical & peer-review forensics summary on an offline mirror
academic-research-kernel openreview-audit --venue-summary ./iclr2027.json
academic-research-kernel openreview-audit --venue-summary ./nips2025.json --topic-regex "agent|memory"

# 2. Audit a specific forum inside an offline OpenReview mirror or saved notes JSON
academic-research-kernel openreview-audit --forum-id "Forum_ID_Here" --mirror-json ./iclr2027.json
academic-research-kernel openreview-audit --input-json ./forum-notes.json --forum-id "Forum_ID_Here"

# 3. Companion repository forensics (local clone, remote owner/repo, or saved tree JSON)
academic-research-kernel repo-forensics ./companion-repo
academic-research-kernel repo-forensics --github-repo "owner/companion-repo"
academic-research-kernel repo-forensics --tree-json ./repo-tree.json
```

## MCP Tools

- `academic_openreview_audit`

## Venue mirror fields

- **ICLR (2024–2027+)**: `rating` (`2, 4, 6, 8, 10` even scale or 2027 `1–4` integer scale), `confidence`, `soundness`, `presentation`, `contribution`, 2027 `informativeness`, and `wc_review`.
- **ICML (2025–2026+)**: `recommendation` (`1–6` integer scale in ICML 2026), `confidence`, and `wc_review`.
- **NeurIPS 2024**: The main track uses `rating` (`1–10`), `confidence`, `soundness`, `presentation`, and `contribution`.
- **NeurIPS 2025**: The main and `Datasets & Benchmarks` tracks use `rating` (`1–6`). In the frozen 2025 mirror, the `Position` track has 125 ratings outside the main scale across 74 papers. The v2 benchmark used `allow_agreement=False` for this count, so it did not treat `agreement` as the primary score.
- **NeurIPS 2026+**: The main and renamed `Evaluations & Datasets` tracks use `rating` (`1–6`); the `Position` track uses `agreement` (`1–5`).
- **COLM**: `rating` (10-point scale), `confidence`, `soundness`, and `wc_review`.

NeurIPS 2025 and 2026+ share `confidence`, `clarity`, `quality`, `significance`, `originality`, `wc_strengths_and_weaknesses`, and `wc_limitations`. Separate tracks and opted-in public `Reject` records before comparing venues.

Single-record parsing tries `rating`, then `recommendation`, then `agreement`. The venue summary uses `agreement` as the primary score only when no retained record has ratings or recommendations.

Only the venue summary uses `replies_avg`. For a retained record with raw scores, it checks only the first element of a nonempty list. The Python function `summarize_venue_mirror` accepts arbitrary-precision nonnegative `int` values directly, without float conversion. `discussion_tracked_submissions` also includes finite nonnegative floats. Booleans, negative numbers, strings, `null`, `NaN` and either sign of infinity are excluded.

For CLI and file-based JSON inputs, Python's standard JSON decoder applies the integer digit limit before the summary runs. `sys.get_int_max_str_digits()` reports the configured limit (4300 decimal digits by default on CPython).

`zero_discussion_submissions` counts only exact zeros, including `-0.0`. The separate `zero_discussion_beyond_reviews_share` measures the fraction of tracked submissions whose reply count does not exceed the number of raw review scores.
