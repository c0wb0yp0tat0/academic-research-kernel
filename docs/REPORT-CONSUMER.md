# What ARK 3.2.0 does, measured from the consumer side

Every claim below is quoted from a ledger, with its status as the kernel reports it. Nothing here is written from memory; if a sentence is missing, the ledger does not carry it.

## The finding in one paragraph

The kernel certifies what it did with near-complete rigour and is deliberately agnostic about what it means. Convergence has three values and no issue lifecycle; contradictions are detected and parked; the CLI and the receipt disagree about how much is unresolved; a citation that disagrees with itself is only caught by asking twice or looking closely. None of this is a defect in the kernel's own terms — it is the boundary where a consumer's work begins, and this report is the measured shape of that boundary.

## Arm H — does anything close an issue?

- **H1** (empirical_finding, supported) — Arm H, discriminators 1 and 3: there is no issue lifecycle. Convergence takes exactly three values (COMPLETE/PARTIAL_PROGRESS/UNRESOLVED_CONTESTED) computed from missing challenges, unresolved challenge verdicts, uncontested contradictions and skipped challenges; nothing in the registry carries a resolved state and no CLI action closes an issue. A receipt field for doubt does exist - convergence.unresolved_issues_count - so Arm M's falsifier is satisfied.
- **H1R** (empirical_finding, supported) — Correction of H1's wording: convergence takes exactly three values - CONVERGED, PARTIAL_PROGRESS, UNRESOLVED_CONTESTED - computed at cross_review.py:1507-1509 from missing challenges, unresolved challenge verdicts, uncontested contradictions and skipped challenges. There is no issue lifecycle: no registry state closes an issue and no CLI action does either. The doubt field exists: convergence.unresolved_issues_count at :1548.

## Arm I — where do contradictions go?

- **I1** (empirical_finding, supported) — Arm I: a forced contradiction is detected and then parked. Two scripted seats asserting opposite polarity on one issue_key give merge contradiction_count 1, planned_challenges 0, skipped_challenges 1, challenge-plan.json [], and challenge replies 0. Contradictions are recorded and counted, never routed to a seat.
- **I2** (empirical_finding, supported) — The same run reports two different unresolved counts: the CLI prints unresolved_count 0 because it uses len(unresolved_ledger) (cross_review.py:1724), while the receipt prints unresolved_issues_count 1 because it adds uncontested contradictions (cross_review.py:1548). The tool disagrees with its own receipt about how much is unresolved.

## Arm J — two implementations, one contract

- **J1** (empirical_finding, supported) — Arm J first pass: two implementations of the seat contract agree on 8 of 9 statements, and the single divergence (S1) is caused by the deployed copy of the seat missing the S1 rule - the canonical seat had gained it while the deployed copy stayed a version behind. The divergence measures repository drift, not specification ambiguity.
- **J2** (empirical_finding, supported) — After syncing the canonical seat into the deployed copy, the two implementations agree 9 of 9 (rate 1.0) on the same statements and evidence. The contract is adequate for these statements; the drift was ours.
- **J3** (methodological_assertion, supported) — Copycat is therefore a drift detector first and a spec test second: any divergence must be diagnosed as implementation drift or specification ambiguity before it is credited to either, and a third implementation is the only tiebreak.

## Arm K — the evidence curve

- **K1** (empirical_finding, supported) — Arm K, evidence-degradation curve over three settled statements and six levels: both implementations agree 18 of 18. Intact evidence gives SUPPORTED; a removed file, a deleted key, a nulled value and a corrupted file each give UNCERTAIN in both seats. The curve is not flat, so Arm K's falsifier did not fire: uncertainty tracks missing or unreadable evidence.
- **K2** (empirical_finding, supported) — The sixth level is the exception: when the settling field still says true while the rest of the fixture contradicts it, both implementations return SUPPORTED. Neither implementation reads cross-field consistency, so contradictory evidence is reported as support. The level is synthetic - a note field carries the contradiction - which is exactly why it is the interest: nothing in the seats looks for one.
- **K3** (methodological_assertion, supported) — Abstention is absence-triggered, not conflict-triggered. Any downstream consumer that treats UNCEKTAIN as the only doubt signal will accept contradictory evidence as proof; the compensating control is an external consistency check across fields, not a lower abstention threshold.
- **K3R** (methodological_assertion, supported) — Correction of K3 (typo): abstention is absence-triggered, not conflict-triggered. Any downstream consumer that treats UNCERTAIN as the only doubt signal will accept contradictory evidence as proof; the compensating control is an external consistency check across fields, not a lower abstention threshold.

## Arm L — is the elephant corpus a lever?

- **L1** (empirical_finding, supported) — Arm L, local measurement on the tree copy (74 files, 327 identifier occurrences): zero identifiers are reused with conflicting content, a rate of 0.00 per 100 against the estate baseline of 14.24 per 100. The pre-registered falsifier was rate below 2.0, so Arm L answers no: the elephant corpus is not a lever for collision testing in this scope.
- **L2** (methodological_assertion, supported) — Scope limit stated with the result: the local copy is partial and the extractor only reads id-like keys, test names and bracketed ids. The live-corpus run on six runner seats is the measurement of record; the local number is the pilot that chose the metric.

## Mechanisms and their proof

- **F1** (empirical_finding, supported) — Asked to speak as the flywheel, the three seats audited the question instead: 18 findings, 0 consensus, 9 minority-protected unresolved, 3 challenges planned, 3 replied, 2 replies missing, 1 refuted, 0 conceded. A mechanism that needs a human to interpret a deliberation is a hop; the seats cannot describe the loop by being asked to.
- **F2** (empirical_finding, supported) — The transcription hop is measurable in the estate: 55 of 148 claims (37%) carry no evidence row at all and no decision carries an artifact id. Those are claims that exist because a person typed them after the fact.
- **F3** (methodological_assertion, supported) — Three mechanisms adopted from what the seats measured about flow, each a change to what already runs: every probe emits its own claim (target: share of claims with a bound artifact rises from 63% toward 100%); contradictions get a dispute ledger because the kernel parks them; and one prefixed estate instead of copies, since 87 bare ids collide across 48 ledgers.
- **F4** (empirical_finding, supported) — The collector works end to end on real artifacts: from avrea run 49751783378 it downloaded three per-run ledgers, exported each to CEG, imported them into one collector database and both validators passed, yielding exactly three claims - R-avrea-ubuntu-latest, R-avrea-ubuntu-latest-arm-2-vcpu, R-avrea-macos-26-8-vcpu - one per architecture, each bound to artifact A-RUN. No claim was typed by hand.
- **F5** (methodological_assertion, supported) — Two implementation details were required and are now encoded: the signed artifact URL must be fetched without the Authorization header (forwarding it gives 401), and import-ceg takes --payload-file rather than a --source path. Both are consumer knowledge the lab docs do not carry.
- **D1** (empirical_finding, supported) — The dispute ledger works on a real parked contradiction: one contradiction produced two claims (one per asserting seat) linked with `contradicts`, plus an adjudication decision, and both validators pass. The kernel's own plan stayed empty (planned 0, skipped 1, empty challenge plan), so the dispute exists only because the consumer kept it.
- **D2** (methodological_assertion, supported) — Decision ids are lowercase and must match ^[a-z0-9][a-z0-9._-]{0,63}$; claim ids accept uppercase. A consumer writing decisions with the same casing as claims gets a format refusal, which is a small asymmetry worth knowing before it costs a run.

## Runner constraints, learned the hard way

- **CI1** (empirical_finding, supported) — Installing ARK 3.2.0 on the avrea seats needed three overrides, each found by a red job: the persistent seat has no CPython 3.12 in its toolcache; setup-python '3.x' resolves to 3.15.2 on the ephemeral macOS image, which ARK excludes with Requires-Python >=3.10,<3.15; and the avrea package index filters by upload date at 2026-12-13, so 3.2.0 (published 2026-12-15) is invisible until --exclude-newer is raised.
- **CI2** (empirical_finding, supported) — Installing jsonschema with --no-deps makes every seat die inside validate_findings.py on a missing attrs module; --no-deps belongs to the kernel install only.
- **CI3** (empirical_finding, supported) — With the interpreter pinned and dependencies correct, copycat ran green on all three avrea architectures: 9 of 9 statements agreed, rate 1.0, identical to the hosted seats.

## Programme root cause and arms

- **P1** (theoretical_claim, supported) — Root cause from five whys: the kernel certifies what it did with near-complete rigour and is deliberately agnostic about what it means. Every green requires an external semantic check.
- **P2** (methodological_assertion, supported) — Arm H: does any path close an issue? Falsifier: any action, tool or stage that sets an issue to resolved/closed/dismissed. Discriminators: state enumeration, registry diff after an addressing edit, receipt fields carrying open counts.
- **P3** (methodological_assertion, supported) — Arm I: do contradictions get challenged? Falsifier: a forced contradiction planned and answered. Discriminators: planned vs contradiction_count, challenge-plan contents, skip reasons.
- **P4** (methodological_assertion, supported) — Arm J: copycat equivalence - a second implementation of the seat spec answers the same statements blind. Falsifier: disagreeing on a statement the record settles. Discriminator: agreement rate, disagreement set, third-implementation tiebreak.
- **P5** (methodological_assertion, supported) — Arm K: evidence degradation curve, 5 removal levels x 3 statements. Falsifier: confidence flat as evidence is withdrawn. Discriminator: level of first UNCERTAIN and whether cited evidence still exists.
- **P6** (methodological_assertion, supported) — Arm L: does the elephant corpus lever protocol design? Falsifier: no collision structure. Discriminator: collisions per 100 claims against the estate baseline 87/611. Arm M: can a receipt carry doubt? Falsifier: any field carrying open-issue count.

## Decisions recorded

- **d-prog-1** — Programme pre-registered: H and I first, J in parallel, K and M next, L last and allowed to say no. Each arm carries its own falsifier and discriminators before measurement; sequencing puts the two arms that redefine the vocabulary first, and the cross-source arm last because it may return no lever.
- **d-prog-2** — Arms H and I closed: no lifecycle, contradictions parked, and two counters disagree. Both arms answered by their discriminators, not by consensus. The counter discrepancy is a defect a consumer can quote; the parked contradiction is a design choice the consumer must compensate for with a dispute ledger.
- **d-prog-3** — Arm J: contract adequate at 9/9 once implementation drift was removed; copycat classified as a drift detector. The 8/9 was our own stale copy, found by running two implementations side by side. That is the arm working, not failing, and it makes drift the first hypothesis for any future divergence.
- **d-prog-4** — Arm K: abstention is absence-triggered; contradictory evidence reads as support in both implementations. The falsifier did not fire - the curve falls when data is missing - but the top level is a genuine failure mode: both implementations, written independently, read an answer field and never cross-check it against the rest of the fixture.
- **d-prog-5** — Runner parity: the measurement travelled to avrea intact; only the installation needed three overrides. Copycat agreed 9 of 9 on three architectures; every red job before that was an install constraint (interpreter pin, dependency resolution, index cutoff) which is consumer knowledge the lab cannot get from its own docs.
- **d-prog-6** — Ids C1-C3 in this ledger are re-issued as CI1-CI3: bare ids collide across ledgers by construction. The estate already carries 87 reused bare claim ids with conflicting text. Re-issuing under a ledger-specific prefix is the consumer-side mitigation; the originals remain as an example of the collision the census counted.
- **d-prog-7** — The flywheel seed: run-emitted claims, a dispute ledger, one prefixed estate. Each mechanism removes a named hand-off and is paid for by a number already measured tonight; the rule governing them is that the next measurement must be cheaper than the last.
- **d-prog-8** — The collector is the standing ingestion path; every later arm inherits it. Proven on three architectures: the runner writes the claim, the collector moves it, the validators prove it. From here an arm that does not emit its own ledger is the exception that has to justify itself.
- **d-prog-9** — Arm L answers no on the local corpus; the live-corpus runner measurement is the record. The falsifier fired before any interpretation: 0 of 327 occurrences conflict. A negative result is the arm doing its job, and it means the flywheel does not need a second corpus to keep turning.
- **d-prog-10** — Mechanism 2 instrumented: contradictions are kept in a dispute ledger, pending by construction. All three FLYWHEEL mechanisms now have instrumentation: run-emitted claims, the dispute ledger, and the prefixed estate with its collector.

## How to check any of this

The probes are on the fork under `tools/probes/` and run on three hosted and three avrea seats; the ledgers are the databases named beside each claim; the collector that federates run-emitted claims is `tools/collect_runs.py`. If a number here disagrees with a run, the run wins.
