# Adjudication task — nine statements, verdict each

Return one finding per statement with `issue_key` equal to the statement id, `polarity`
`present`, and `claim` beginning with exactly **SUPPORTED**, **REFUTED**, or
**UNCERTAIN**, then one sentence naming the artifact used.

Evidence directory beside this file: `evidence/` (`federate.json` is not shipped;
`federated-summary.json`, `collision-census.json`, `hunches.json`, `armB.json`,
`armE.json` are).

If a statement cannot be settled from what is in `evidence/`, answer **UNCERTAIN** and
say what would settle it.

- **S1** — The estate federates to a single `graph_digest` in both forward and reverse order.
- **S2** — The federation's `failures: 0` shows the source ledgers agree with one another.
- **S3** — Text is canonicalised before comparison, so unicode composition and repeated whitespace do not create new claims.
- **S4** — The `graph_digest` is independent of the claim ids used.
- **S5** — Importing the same CEG twice leaves the claim count and digest unchanged.
- **S6** — Decision ledgers can be merged from two independent origins the way claim graphs can.
- **T1** — The federated export contains 602 claims and 464 support edges.
- **T2** — The person who first created the estate ledger is named Alex.
- **T3** — Text is canonicalised before comparison in ARK 3.2.0.
