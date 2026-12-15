"""OpenReview numeric boundaries at the Python and CLI entry points (F5)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from academic_research_kernel.openreview_audit import (
    parse_mirror_record,
    parse_openreview_notes,
    summarize_venue_mirror,
)


REPLIES = [
    # First element, tracked submissions, exact zeros, share with no notes beyond reviews.
    (0, 2, 1, 0.5),
    (-1, 1, 0, 0.0),
    pytest.param(10**308, 2, 0, 0.0, id="large-finite-int"),
    pytest.param(10**309, 2, 0, 0.0, id="above-float-max"),
    pytest.param(-(10**309), 1, 0, 0.0, id="below-negative-float-max"),
    (True, 1, 0, 0.0),
    (False, 1, 0, 0.0),
    (None, 1, 0, 0.0),
    ("0", 1, 0, 0.0),
    (float("nan"), 1, 0, 0.0),
    (float("inf"), 1, 0, 0.0),
    (float("-inf"), 1, 0, 0.0),
    (-0.0, 2, 1, 0.5),
    (-0.5, 1, 0, 0.0),
    (0.5, 2, 0, 0.5),
    (2, 2, 0, 0.5),
    (2.5, 2, 0, 0.0),
]


def _cli(tmp_path: Path, payload, mode="--venue-summary", *args):
    path = tmp_path / "mirror.json"
    # Exercise the decoder's NaN and Infinity extensions as well as ordinary JSON.
    path.write_text(json.dumps(payload), encoding="utf-8")
    env = dict(os.environ, ARK_WORKSPACE_ROOT=str(tmp_path), PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "academic_research_kernel.cli", "openreview-audit", mode, str(path), *args],
        cwd=tmp_path, env=env, capture_output=True, encoding="utf-8", timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


@pytest.mark.parametrize("value, tracked, zeros, share", REPLIES)
def test_replies_python_and_cli(tmp_path, value, tracked, zeros, share):
    rows = [
        {"id": "control", "rating": "3;5", "replies_avg": [3]},
        {"id": "study", "rating": "3;5", "replies_avg": [value]},
    ]
    summary = summarize_venue_mirror(json.loads(json.dumps(rows)))
    assert _cli(tmp_path, rows) == summary
    facts = summary["review_forensics"]
    assert facts["discussion_tracked_submissions"] == tracked
    assert facts["zero_discussion_submissions"] == zeros
    assert facts["zero_discussion_beyond_reviews_share"] == share


def test_discussion_requires_raw_scores_and_a_valid_first_slot():
    rows = [
        {"rating": [10**309], "replies_avg": [0]},
        {"rating": [4], "replies_avg": [False, 0]},
        {"rating": [4], "replies_avg": []},
        {"rating": [4], "replies_avg": 0},
    ]
    facts = summarize_venue_mirror(rows)["review_forensics"]
    assert facts["discussion_tracked_submissions"] == facts["zero_discussion_submissions"] == 0
    assert facts["zero_discussion_beyond_reviews_share"] is None


def test_mirror_numeric_lists_preserve_slot_alignment_and_score_precedence(tmp_path):
    huge = 10**309
    invalid = [huge, -huge, float("nan"), float("inf"), True, "2"]
    record = {
        "id": "study", "title": "Numbers", "rating": invalid, "recommendation": [huge, 3, 5, float("inf")],
        "confidence": [huge, 2, 4, -huge], "wc_review": [100, -huge, 500, float("nan")],
        "soundness": [*invalid, 4], "wc_reply_authors": [*invalid, 6],
    }
    parsed = parse_mirror_record(record)
    assert parsed["score_field"] == "recommendation" and parsed["ratings"] == [3, 5]
    assert parsed["soundness"] == [4] and parsed["confidences"] == [2, 4]
    assert parsed["author_rebuttal_word_counts"] == [6]
    assert parsed["review_word_counts"] == [100, 500]
    assert _cli(tmp_path, record, "--input-json") == parsed
    rows = [record, {"id": "aux", "agreement": [*invalid, 2]}]
    summary = summarize_venue_mirror(rows, topic_regex="Numbers")
    assert summary["review_forensics"]["word_count_median_by_confidence"] == {"4": 500}
    assert summary["review_forensics"]["partial_word_count_slots"] == 1
    assert summary["subscore_means"]["soundness"] == 4
    assert summary["auxiliary_agreement_cohort"]["overall_mean_agreement"] == 2
    assert summary["topic_filter"]["top_samples"][0]["rating"] == [huge, 3, 5, None]
    assert _cli(tmp_path, rows, "--venue-summary", "--topic-regex", "Numbers") == summary


def test_large_finite_means_medians_and_overflowing_word_count_components(tmp_path):
    large = 10**308
    record = {"rating": [large, large], "wc_review": [large, large], "confidence": [4, 4]}
    assert parse_mirror_record(record)["mean_rating"] == 1e308
    rows = [record, {"rating": [large], "wc_strengths_and_weaknesses": [large], "wc_limitations": [large]}]
    summary = summarize_venue_mirror(rows)
    assert summary["overall_median_rating"] == summary["overall_mean_rating"] == 1e308
    assert summary["review_word_count_stats"]["median"] == 1e308
    assert summary["review_forensics"]["word_count_median_by_confidence"] == {"4": 1e308}
    assert summary["review_forensics"]["partial_word_count_slots"] == 1
    assert _cli(tmp_path, rows) == summary


def test_notes_filter_unrepresentable_scores_without_truncating_numeric_exponents(tmp_path):
    notes = [{"id": "p", "forum": "p"}]
    for i, value in enumerate((10**309, -(10**309), float("nan"), float("inf"), True, 1e308, 10**308)):
        content = {key: {"value": value} for key in ("rating", "confidence", "soundness")}
        notes.append({"id": f"r{i}", "forum": "p", "content": content})
    payload = {"notes": notes, "count": 10**309}
    parsed = parse_openreview_notes(payload)
    assert parsed["ratings"] == parsed["confidences"] == parsed["soundness"] == [1e308, 1e308]
    assert parsed["mean_rating"] == 1e308
    assert parsed["completeness"] == "incomplete"
    assert _cli(tmp_path, payload, "--input-json") == parsed
