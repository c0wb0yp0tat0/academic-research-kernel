# Consumer notes

Small things learned while driving the kernel from outside. Each one was observed; each
has a test or a probe somewhere in this repo.

## Seat prompts and `review-finding.schema.json`

`cross_review` writes a prompt that asks each seat for `id`, `target`, `issue_key`,
`polarity`, `severity`, `claim` and `evidence`. `schemas/review-finding.schema.json`
additionally requires `kind`, one of `bug | security | invariant | perf |
spec_mismatch | suggestion`. A seat that follows the prompt literally produces findings
that do not validate; adding `kind` is enough, and `tools/reference_seat.py` does that.
Nothing downstream rejects the non-conformant findings, so the mismatch is silent
unless a consumer validates.

`tests/test_consumer_contracts.py` pins the satisfiable direction.

## Kernel-executed provenance

See `docs/CONSUMER-PROVENANCE.md`: an external consumer can earn a
`kernel_executed` binding, but only by running a computing tool and letting the kernel
write the payload.

## Workspace confinement

MCP `db_path` must sit inside the process working directory; anything else is refused
with *"Path escapes workspace root"*.
