# What the flywheel needs

Written after asking three seats to speak *as* the loop. They mostly audited the question
instead — 18 findings, 0 consensus, 9 minority-protected, 1 refutation, 2 replies missing —
which is itself the first fact: a flywheel cannot describe itself by being asked to, and any
mechanism that needs a human to interpret a deliberation is a hop.

So this document takes the three things the seats measured that were actually about flow,
and commits to them as mechanisms. Each is a change to what already runs, not an addition.

## 1. The run writes its own record

**What it is.** Every probe ends by emitting a claim bound to the artifact it produced:
`tools/emit_claim.py` registers the result, adds the claim, runs both validators, and the
ledger database is uploaded with the run.

**The hop it removes.** Measurement → human transcription. Tonight's baseline, measured by a
seat against the whole estate: **55 of 148 claims (37%) have no evidence row at all**, and no
decision carries an artifact id. Every one of those is a claim that exists because a person
typed it after the fact.

**What it costs.** Duplicate claims when a run is retried, and artifact noise in the ledger.
The number that pays for it is the same number: the share of claims with a bound artifact,
which can now be moved from 63% toward 100% by runners rather than by diligence.

**How we know it worked.** Claims with a bound artifact rises; hand-typed claims stop
appearing in the diff of a session.

## 2. The contradiction gets its own ledger

**What it is.** The kernel detects contradictions and then parks them: measured tonight, a
forced contradiction gives `contradiction_count 1`, `planned_challenges 0`,
`skipped_challenges 1`, an empty challenge plan, and a CLI report of `unresolved_count 0`
beside a receipt that says `unresolved_issues_count 1`. The consumer's move is a dispute
ledger that a contradiction is written into at the moment it is detected, with the same
content-addressed discipline the kernel uses for claims.

**The hop it removes.** Detection → someone noticing. A parked contradiction never reaches a
seat, so no process inside the loop escalates it.

**What it costs.** A second bookkeeping surface that must be federated separately, because the
kernel refuses to federate decisions (measured: `state_events` must stay sequence-monotonic).

**How we know it worked.** Parked contradictions adjudicated per epoch; target is not zero
contradictions — it is zero contradictions that no one ever looked at.

## 3. One estate, prefixed ids

**What it is.** Prefix namespaces by convention, and one federation that ingests every
ledger: measured tonight at **591 claims, 274 artifacts, zero failures** in both directions,
identical digest `cfbbfcc1577b…`, verified again off-host.

**The hop it removes.** Ledger → ledger copy. The 87 bare claim ids that collide across 48
ledgers (`C1` alone carried 29 meanings) are what the copy hop produces.

**What it costs.** Merge cost grows with the estate; the federation takes ~400 s today. And a prefix is a
convention, not a kernel capability: prefixing makes collisions rarer without making them detectable, so the
census has to be run on bare ids deliberately, not inferred from a green merge. The
number that pays for it is colliding ids per federation — 87 today, and the only way that
number falls is by one estate instead of many copies.

**How we know it worked.** Reused bare ids per federation falls; a claim cited by prefix
resolves to exactly one ledger.

## The rule that governs all three

Prefer the mechanism that makes the next measurement cheaper than the last. If a mechanism
needs a new ritual to survive, it is a bolt-on and it will be abandoned the first busy night.
