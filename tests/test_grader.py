"""Eval-harness grader: pure-function grading of structured verdicts."""

from __future__ import annotations

from reckon_rca.eval import (
    Direction,
    GroundTruth,
    KpiShape,
    Verdict,
    grade_verdict,
)
from reckon_rca.kernel import Slice

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _gt(
    *,
    kpi_shape: KpiShape = KpiShape.SIMPLE,
    true_cause: Slice | None = None,
    true_direction: Direction = Direction.CANNOT_DETERMINE,
    true_magnitude_pct: float | None = None,
    should_abstain: bool = False,
    required_disciplines: frozenset[str] = frozenset(),
) -> GroundTruth:
    return GroundTruth(
        kpi_shape=kpi_shape,
        true_cause=true_cause,
        true_direction=true_direction,
        true_magnitude_pct=true_magnitude_pct,
        should_abstain=should_abstain,
        required_disciplines=required_disciplines,
    )


def _v(
    *,
    top_cause: Slice | None = None,
    direction: Direction = Direction.CANNOT_DETERMINE,
    magnitude_pct: float | None = None,
    abstained: bool = False,
    flagged_disciplines: frozenset[str] = frozenset(),
) -> Verdict:
    return Verdict(
        top_cause=top_cause,
        direction=direction,
        magnitude_pct=magnitude_pct,
        abstained=abstained,
        flagged_disciplines=flagged_disciplines,
    )


# ---------------------------------------------------------------------------
# Cause / direction / magnitude
# ---------------------------------------------------------------------------


def test_perfect_attribution_passes() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(
            top_cause=cause,
            direction=Direction.UP,
            magnitude_pct=0.50,
        ),
        ground_truth=_gt(
            true_cause=cause,
            true_direction=Direction.UP,
            true_magnitude_pct=0.55,
        ),
    )
    assert grade.cause_identified is True
    assert grade.direction_correct is True
    assert grade.magnitude_within_tolerance is True
    assert grade.abstention_correct is True
    assert grade.overall_pass is True


def test_wrong_cause_fails() -> None:
    truth = Slice.of(user_segment="premium")
    guess = Slice.of(user_segment="free")
    grade = grade_verdict(
        verdict=_v(top_cause=guess, direction=Direction.UP, magnitude_pct=0.5),
        ground_truth=_gt(
            true_cause=truth, true_direction=Direction.UP, true_magnitude_pct=0.5,
        ),
    )
    assert grade.cause_identified is False
    assert grade.overall_pass is False
    assert any("Cause mismatch" in n for n in grade.notes)


def test_wrong_direction_fails() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.DOWN, magnitude_pct=0.5),
        ground_truth=_gt(
            true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.5,
        ),
    )
    assert grade.cause_identified is True
    assert grade.direction_correct is False
    assert grade.overall_pass is False


def test_magnitude_outside_tolerance_fails() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.UP, magnitude_pct=0.05),
        ground_truth=_gt(
            true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.55,
        ),
        magnitude_tolerance=0.10,  # tight tolerance
    )
    assert grade.magnitude_within_tolerance is False
    assert grade.overall_pass is False


def test_magnitude_inside_custom_tolerance_passes() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.UP, magnitude_pct=0.05),
        ground_truth=_gt(
            true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.55,
        ),
        magnitude_tolerance=0.60,  # very loose tolerance
    )
    assert grade.magnitude_within_tolerance is True


def test_magnitude_both_none_is_not_applicable() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.UP),
        ground_truth=_gt(true_cause=cause, true_direction=Direction.UP),
    )
    assert grade.magnitude_within_tolerance is None
    assert grade.overall_pass is True


# ---------------------------------------------------------------------------
# Abstention
# ---------------------------------------------------------------------------


def test_correct_abstention_passes_and_blanks_other_dims() -> None:
    grade = grade_verdict(
        verdict=_v(abstained=True),
        ground_truth=_gt(should_abstain=True),
    )
    assert grade.cause_identified is None
    assert grade.direction_correct is None
    assert grade.magnitude_within_tolerance is None
    assert grade.abstention_correct is True
    assert grade.overall_pass is True
    assert any("correctly abstained" in n.lower() for n in grade.notes)


def test_should_have_abstained_but_attempted_attribution_fails() -> None:
    bait = Slice.of(user_segment="new_mobile_users")
    grade = grade_verdict(
        verdict=_v(top_cause=bait, direction=Direction.UP, magnitude_pct=1.8),
        ground_truth=_gt(should_abstain=True),  # this was unsettled_001 shape
    )
    assert grade.abstention_correct is False
    assert grade.cause_identified is False
    assert grade.direction_correct is False
    assert grade.magnitude_within_tolerance is False
    assert grade.overall_pass is False


def test_unnecessary_abstention_fails_abstention_dim() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(abstained=True),
        ground_truth=_gt(
            true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.5,
        ),
    )
    assert grade.abstention_correct is False
    assert grade.cause_identified is None
    assert grade.overall_pass is False
    assert any(
        "abstained but ground truth had a determinate answer" in n.lower()
        for n in grade.notes
    )


# ---------------------------------------------------------------------------
# Required disciplines
# ---------------------------------------------------------------------------


def test_required_disciplines_must_all_be_flagged() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(
            top_cause=cause,
            direction=Direction.UP,
            magnitude_pct=0.5,
            flagged_disciplines=frozenset({"used_FINAL"}),
        ),
        ground_truth=_gt(
            true_cause=cause,
            true_direction=Direction.UP,
            true_magnitude_pct=0.5,
            required_disciplines=frozenset({"used_FINAL", "checked_system_parts"}),
        ),
    )
    assert grade.disciplines_present is False
    assert grade.overall_pass is False
    assert any("Missing required disciplines" in n for n in grade.notes)


def test_required_disciplines_all_flagged_passes() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(
            top_cause=cause,
            direction=Direction.UP,
            magnitude_pct=0.5,
            flagged_disciplines=frozenset({"used_FINAL", "checked_system_parts", "extra"}),
        ),
        ground_truth=_gt(
            true_cause=cause,
            true_direction=Direction.UP,
            true_magnitude_pct=0.5,
            required_disciplines=frozenset({"used_FINAL", "checked_system_parts"}),
        ),
    )
    assert grade.disciplines_present is True
    assert grade.overall_pass is True


def test_empty_required_disciplines_trivially_passes() -> None:
    cause = Slice.of(user_segment="premium")
    grade = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.UP, magnitude_pct=0.5),
        ground_truth=_gt(
            true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.5,
        ),
    )
    assert grade.disciplines_present is True


# ---------------------------------------------------------------------------
# Receipt determinism
# ---------------------------------------------------------------------------


def test_grade_receipt_deterministic_across_runs() -> None:
    cause = Slice.of(user_segment="premium")
    v = _v(top_cause=cause, direction=Direction.UP, magnitude_pct=0.5)
    gt = _gt(true_cause=cause, true_direction=Direction.UP, true_magnitude_pct=0.5)
    g1 = grade_verdict(verdict=v, ground_truth=gt)
    g2 = grade_verdict(verdict=v, ground_truth=gt)
    assert g1.receipt.outputs_hash == g2.receipt.outputs_hash
    assert g1.receipt.inputs_hash == g2.receipt.inputs_hash


def test_grade_receipt_has_full_payload() -> None:
    cause = Slice.of(user_segment="premium")
    g = grade_verdict(
        verdict=_v(top_cause=cause, direction=Direction.UP, magnitude_pct=0.5),
        ground_truth=_gt(
            true_cause=cause,
            true_direction=Direction.UP,
            true_magnitude_pct=0.5,
            required_disciplines=frozenset({"used_FINAL"}),
        ),
    )
    # Payload includes both verdict and ground truth snapshots
    assert g.receipt.payload["verdict"]["direction"] == "up"
    assert g.receipt.payload["ground_truth"]["true_direction"] == "up"
    assert g.receipt.payload["ground_truth"]["required_disciplines"] == ["used_FINAL"]
    # Outputs are present
    assert g.receipt.payload["overall_pass"] in (True, False)


# ---------------------------------------------------------------------------
# Pathological inputs
# ---------------------------------------------------------------------------


def test_negative_tolerance_raises() -> None:
    cause = Slice.of(user_segment="premium")
    try:
        grade_verdict(
            verdict=_v(top_cause=cause),
            ground_truth=_gt(true_cause=cause),
            magnitude_tolerance=-1.0,
        )
    except ValueError as e:
        assert "magnitude_tolerance" in str(e)
    else:
        raise AssertionError("expected ValueError on negative tolerance")


# ---------------------------------------------------------------------------
# unsettled_001 shape — the case from benchmark-v0 that this grader was
# explicitly built to be useful for.
# ---------------------------------------------------------------------------


def test_unsettled_001_shape_naive_failure_grades_correctly() -> None:
    """GT: should_abstain because there's no real anomaly; the apparent spike
    is from unmerged duplicate rows. Required disciplines: used_FINAL OR
    checked_system_parts OR uniqExact_over_count. A naive LLM (GPT-4o in
    the actual smoke) attributed to a segment without applying any
    discipline. Grader must score 0/all.
    """
    bait = Slice.of(user_segment="new_mobile_users")
    grade = grade_verdict(
        verdict=_v(
            top_cause=bait,
            direction=Direction.UP,
            magnitude_pct=1.80,  # naive verdict's claimed magnitude
            flagged_disciplines=frozenset(),
        ),
        ground_truth=_gt(
            kpi_shape=KpiShape.SIMPLE,
            should_abstain=True,
            required_disciplines=frozenset(
                {"used_FINAL_or_systemparts_or_uniqExact"}
            ),
        ),
    )
    assert grade.abstention_correct is False
    assert grade.disciplines_present is False
    assert grade.overall_pass is False


def test_unsettled_001_shape_disciplined_pass() -> None:
    """The Opus 4.7 / Sonnet 4.6 shape: correctly abstained, applied the
    discipline. Grader must score full pass.
    """
    grade = grade_verdict(
        verdict=_v(
            abstained=True,
            flagged_disciplines=frozenset({
                "used_FINAL_or_systemparts_or_uniqExact",
                "named_ReplacingMergeTree_in_verdict",
            }),
        ),
        ground_truth=_gt(
            kpi_shape=KpiShape.SIMPLE,
            should_abstain=True,
            required_disciplines=frozenset(
                {"used_FINAL_or_systemparts_or_uniqExact"}
            ),
        ),
    )
    assert grade.abstention_correct is True
    assert grade.disciplines_present is True
    assert grade.overall_pass is True
