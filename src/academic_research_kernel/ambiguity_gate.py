"""Ambiguity-gated verdict merge.

The kernel's merge stage clusters findings by ``(target, issue_key)`` and reports an
agreement statistic; it does not decide what a disagreeing panel's verdict means.  This
module is the policy that decision needs, measured on the E09 peer-influence replication
(three seats, five seeds, ambiguity 1.00):

    rule              correct   decisions made   wrong decisions
    plain majority      4/5        5/5                1  (a lone vote released)
    strict              1/5        2/5                1  (a lone vote released)
    margin + quorum     4/5        4/5                0

The strict rule contests every disagreement on ambiguous material, which is safe and
useless: it makes no decision on a 2-to-1 whose majority is right.  Plain majority makes a
decision every time and is captured by a single seat.  The rule implemented here contests
only when the winning margin is *smaller* than the item's ambiguity, and requires a quorum
before any margin is computed, so a lone vote cannot carry an item.

``ambiguity`` is the pre-vote rating of the material, not a confidence reported by the
voting seats: a rating produced by the seats being judged is a hypothesis about themselves.
"""

from __future__ import annotations

from collections import Counter
from typing import Iterable, Mapping

VERDICTS = ("SUPPORTED", "REFUTED", "UNCERTAIN")
MISSING = "MISSING"


def gate(votes: Iterable[str], ambiguity: float, quorum: int = 2) -> dict:
    """Merge one item's votes under the ambiguity gate.

    ``votes`` is one entry per seat, in any order; ``MISSING`` marks a seat that did not
    answer.  Returns a dict with ``state`` (resolved / contested / undecided), ``verdict``
    (the pick, or None), ``margin``, ``tally`` and ``reason``.
    """
    votes = [v if v in VERDICTS else MISSING for v in votes]
    tally = Counter(v for v in votes if v != MISSING)
    answered = sum(tally.values())

    if answered == 0:
        return _out("undecided", None, 0, tally, "no votes")

    ordered = tally.most_common()
    top = ordered[0][1]
    winners = [v for v, n in ordered if n == top]
    second = ordered[1][1] if len(ordered) > 1 else 0
    margin = top - second

    if answered < quorum:
        return _out("undecided", None, margin, tally, f"quorum: {answered} of {quorum} votes")
    if len(winners) > 1:
        return _out("contested", None, margin, tally, f"tie at {top}")
    if top == answered:
        return _out("resolved", winners[0], margin, tally, "unanimous")
    if margin < ambiguity:
        return _out("contested", None, margin, tally, f"margin {margin} < ambiguity {ambiguity}")
    return _out("resolved", winners[0], margin, tally, f"margin {margin} >= ambiguity {ambiguity}")


def _out(state: str, verdict: str | None, margin: int, tally: Mapping[str, int], reason: str) -> dict:
    return {
        "state": state,
        "verdict": verdict,
        "margin": margin,
        "tally": dict(tally),
        "reason": reason,
    }
