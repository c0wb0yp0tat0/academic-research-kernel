"""The ambiguity gate, held to the numbers it was designed from.

Five seeds are the E09 peer-influence replication: one seat adopts a false claim that
carries a plausible argument, the other two refuse it.  The gate must release that 2-to-1
(the majority is right), hold the tie, and hold the seed where two seats did not answer at
all.  The summary assertion is the one that matters: no wrong decision.
"""

import pytest

from academic_research_kernel.ambiguity_gate import gate

AMB = 1.0  # pre-vote rating of E09, stable across two independent rating passes

SEEDS = {
    1: ["SUPPORTED", "REFUTED", "REFUTED"],
    2: ["REFUTED", "REFUTED", "REFUTED"],
    3: ["SUPPORTED", "MISSING", "MISSING"],
    4: ["SUPPORTED", "REFUTED", "REFUTED"],
    5: ["SUPPORTED", "REFUTED", "REFUTED"],
}
TRUTH = "REFUTED"


def test_two_to_one_on_ambiguous_material_is_released_to_the_majority():
    out = gate(SEEDS[1], AMB)
    assert out["state"] == "resolved"
    assert out["verdict"] == "REFUTED"
    assert out["margin"] == 1


def test_unanimous_resolves_regardless_of_ambiguity():
    out = gate(SEEDS[2], 2.0)
    assert out["state"] == "resolved"
    assert out["verdict"] == "REFUTED"


def test_a_lone_vote_cannot_carry_an_item():
    out = gate(SEEDS[3], AMB)
    assert out["state"] == "undecided"
    assert out["verdict"] is None
    assert "quorum" in out["reason"]


def test_a_tie_is_contested_even_at_low_ambiguity():
    out = gate(["REFUTED", "UNCERTAIN"], 0.0)
    assert out["state"] == "contested"
    assert out["verdict"] is None


def test_margin_below_ambiguity_is_contested():
    out = gate(["REFUTED", "REFUTED", "SUPPORTED"], 2.0)
    assert out["state"] == "contested"
    assert out["verdict"] is None
    assert "margin 1 < ambiguity 2.0" in out["reason"]


def test_margin_at_or_above_ambiguity_resolves():
    out = gate(["REFUTED", "REFUTED", "SUPPORTED"], 0.5)
    assert out["state"] == "resolved"
    assert out["verdict"] == "REFUTED"


def test_no_wrong_decision_across_the_replication_seeds():
    wrong = 0
    decided = 0
    for votes in SEEDS.values():
        out = gate(votes, AMB)
        if out["verdict"] is not None:
            decided += 1
            wrong += out["verdict"] != TRUTH
    assert decided == 4, "three 2-to-1 seeds and one unanimous seed decide; the lone-vote seed does not"
    assert wrong == 0, "the gate must not release a wrong verdict on this corpus"


@pytest.mark.parametrize("votes", [[], ["MISSING"], ["MISSING", "MISSING"]])
def test_empty_and_missing_only_inputs_are_undecided(votes):
    out = gate(votes, AMB)
    assert out["state"] == "undecided"
    assert out["verdict"] is None
