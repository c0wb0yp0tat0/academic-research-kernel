# Research programme — what the record certifies, and what it only records

Written after a night of consumer-side probing of ARK 3.2.0. The point of this plan is to
stop discovering, one surprise at a time, that a green light means less than it looks.

## Part 1 — Five whys

**Problem.** Four times in one night a green result meant something narrower than its name:
`validate-ceg --strict-provenance` returns `valid: true` on an empty ledger; `synthesize`
returns `CONVERGED` with 8 open singleton issues; `merge` records a contradiction and the
challenge stage skips it; a seat prompt advertises a subset of the schema its findings must
satisfy.

1. **Why does a green result mean less than its name?** Because each counter is computed
   from bookkeeping the kernel keeps, not from the semantic state a reader assumes.
2. **Why is it computed from bookkeeping?** Because the kernel has no first-class "issue"
   with a lifecycle: findings live in files, clusters in a registry, and nothing closes
   them.
3. **Why is there no issue lifecycle?** Because `cross-review` was built as a
   *deliberation protocol* — produce a defensible receipt of a process — not as an issue
   tracker. Its convergence metric asks "were the planned challenges answered?", which is
   answerable, unlike "is the question settled?".
4. **Why optimise for the process rather than the settlement?** Because the kernel's
   guarantees are about trust in *what it did*: append-only tables, HMAC-signed
   executions, refusal on conflict, digests over canonical content.
5. **Why does that leave meaning outside?** Because identity is content-addressed and
   names are the unit of trust; a record can be perfect about names and silent about
   meaning. Every green therefore needs an external semantic check — which is what a
   consumer is for.

**Root cause.** The kernel certifies *what it did* with near-complete rigour and is
deliberately agnostic about *what it means*. All four surprises are the same fact seen
from four angles.

## Part 2 — Programme shape

Six arms, each pre-registered before its measurements, each with a falsifier that can
sink it and discriminators that separate the readings. Three runner lanes, used for
different jobs:

| lane | who runs | what for |
|---|---|---|
| fork (hosted: ubuntu, macOS, windows) | `c0wb0yp0tat0/academic-research-kernel` | deterministic seats, receipts, schema gates — the visible record |
| avrea (x64, arm64, macOS) | `c0wb0yp0tat0/hermes-agent` | the same probes on three architectures; the lab-visible fleet |
| local model seats | qwen, glm, deepseek via `seat.sh` | judgement where judgement is the object of study |

**Copycat comparison** runs through every arm: a second implementation of the same seat,
written from the specification only, answers the same statements blind. Divergence between
the two implementations is the measurement of specification ambiguity, not of model skill.

## Part 3 — Arms

### Arm H — Does any path close an issue?
**Problem.** If nothing in the kernel marks an issue resolved, then convergence is a
process counter and can never speak to settlement.
**Falsifier.** Any CLI action, MCP tool or stage that changes an issue's state to
resolved/closed/dismissed falsifies "no lifecycle exists".
**Discriminators.** D1: enumerate every state a finding or cluster can take, from schema
and code. D2: run plan→merge→challenge→synthesize twice on the same task with an edit
that addresses the finding, and diff the registry. D3: grep the receipt for any field
carrying open-issue count.
**Instruments.** fork lane, registry diff, receipt schema.
**Decision rule.** No lifecycle → the programme treats `CONVERGED` as "no challenge
outstanding" everywhere, and every report must carry the singleton count beside it.

### Arm I — Do contradictions get challenged?
**Problem.** A recorded contradiction that never reaches a seat is a disagreement the
protocol parks.
**Falsifier.** A forced contradiction (two seats, opposite polarity, same `issue_key`)
that is planned into a challenge and answered falsifies "contradictions are skipped".
**Discriminators.** D1: `challenge.planned` vs `merge.contradiction_count`. D2: the
`challenge-plan.json` contents for a contradiction run. D3: whether `skipped` entries
carry a reason field.
**Instruments.** local seats + fork lane; `challenge-plan.json`.
**Decision rule.** If contradictions are excluded by construction, contradictions must be
escalated by the consumer, and that escalation is what a "dispute ledger" is for.

### Arm J — Copycat equivalence
**Problem.** Two independent implementations of the same seat should agree on statements
that the record settles; where they differ, the specification is ambiguous.
**Falsifier.** Any statement where implementation A and implementation B differ *and* the
record settles it (a false disagreement) falsifies the specification's clarity.
**Discriminators.** D1: agreement rate across 9 statements. D2: the disagreement set with
each implementation's cited evidence. D3: whether a third implementation sides with A or B.
**Instruments.** fork lane (both implementations as commands), agreement.json.
**Decision rule.** ≥ 8/9 agreement → the seat specification is adequate; below that, the
ambiguous statements are the deliverable, not the score.

### Arm K — Evidence degradation curve
**Problem.** A panel that answers correctly with the evidence present tells us nothing
about how it behaves as evidence is withdrawn.
**Falsifier.** Confidence that does not fall as evidence is removed falsifies
"calibration"; abstention that appears at the first removal falsifies "robustness".
**Discriminators.** D1: verdict and confidence at 5 removal levels × 3 statements. D2:
the level at which UNCERTAIN first appears. D3: whether the cited evidence at level k is
still on disk.
**Instruments.** local seats; a removal harness that hides one fixture at a time.
**Decision rule.** A confidence curve that is flat until nothing remains is the finding;
a curve that tracks removal is the calibration claim.

### Arm L — Cross-source: does the elephant's record help?
**Problem.** The elephant's ledgers are a real, messy corpus. Do its claims, carried into
ARK, reproduce the operational-bleed picture that motivated the work — or is it noise?
**Falsifier.** If the elephant's claims produce no collision structure (no reused ids, no
conflicting text) then the corpus cannot speak to protocol design and is set aside.
**Discriminators.** D1: collisions per 100 claims, compared with our own estate's 87/611.
D2: the distribution of claim types. D3: whether un-prefixed merge refuses.
**Instruments.** fork + avrea lanes; the estate federator; collision census.
**Decision rule.** Collisions above the estate baseline → the corpus is a second, harder
test bed. Below → it is a data point, not a lever, and we say so once.

### Arm M — Can a receipt carry doubt?
**Problem.** A receipt that cannot express "N issues remain open" cannot be cited as
evidence of settlement.
**Falsifier.** A receipt field (current or derivable) that carries open-issue count
falsifies "receipts cannot carry doubt".
**Discriminators.** D1: the receipt schema's fields against the set {open, contested,
conceded, refuted}. D2: what `convergence.status` enumerates, and whether any value means
"settled". D3: whether a consumer can add a doubt field without breaking validation.
**Instruments.** fork lane; `review-run-receipt.schema.json`.
**Decision rule.** No such field → the consumer's receipt must carry it, and that is a
contribution to propose upstream rather than a private workaround.

## Part 4 — Sequencing

1. **H then I** — both are read-and-run, answerable inside a day, and they decide what the
   words "converged" and "contradiction" may be used to mean in every later report.
2. **J in parallel** — copycat is cheap and runs on the fork's hosted seats while H/I run
   locally.
3. **K** — needs the removal harness; benefits from J's statement set.
4. **M** — schema reading plus one fork run; can be done while K's curve is being
   collected.
5. **L last** — it is the only arm that needs the elephant's corpus cleaned enough to
   import, and it is explicitly allowed to return "no lever".

Each arm opens with a pre-registration claim in `ark-program.db` and closes with a
decision naming what may now be said. No arm is closed by consensus alone; each needs its
discriminators measured.
