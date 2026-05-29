"""Deterministic grader: `grade_verdict(verdict, ground_truth) -> Grade`.

A pure function from a structured LLM verdict + structured ground truth to
a structured grade. No I/O, no LLM calls, no nondeterminism.

Grade dimensions:
- ``cause_identified``       — top_cause matches ground_truth (None when GT abstains)
- ``direction_correct``      — direction matches (None when GT abstains)
- ``magnitude_within_tolerance`` — |verdict.mag − truth.mag| <= tolerance (None when GT abstains)
- ``abstention_correct``     — verdict.abstained matches truth.should_abstain
- ``disciplines_present``    — required_disciplines ⊆ flagged_disciplines
- ``overall_pass``           — abstention_correct AND every applicable dim AND disciplines_present

A receipt is emitted with the inputs + outputs hashed so the grade is
replay-checkable.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from reckon_rca import __version__
from reckon_rca._hashing import stable_hash
from reckon_rca.kernel.base import Slice
from reckon_rca.receipts.schema import StageReceipt

DEFAULT_MAGNITUDE_TOLERANCE = 0.20  # 20 percentage points absolute
"""Default magnitude tolerance for grading: abs(verdict_pct - truth_pct) <= 0.20.

Tuned for warehouse-RCA verdicts where rough magnitude (within ~20pp) is
operationally what matters. Override per-call via the
``magnitude_tolerance`` keyword on ``grade_verdict``.
"""


class Direction(StrEnum):
    UP = "up"
    DOWN = "down"
    NO_CHANGE = "no_change"
    CANNOT_DETERMINE = "cannot_determine"


class KpiShape(StrEnum):
    SIMPLE = "simple"
    RATIO = "ratio"
    FUNNEL = "funnel"


@dataclass(frozen=True)
class Verdict:
    """Structured verdict from any RCA tool.

    Free-form LLM prose must be parsed into this shape before grading.
    ``flagged_disciplines`` is a free-form set of strings identifying
    discipline-checks the verdict claims to have applied (e.g.,
    ``"used_FINAL"``, ``"checked_system_parts"``,
    ``"uniqExact_over_uniq"``, ``"flagged_simpsons_paradox"``,
    ``"flagged_stage_cancellation"``). Strings are convention-only; the
    grader compares set membership against ``GroundTruth.required_disciplines``.
    """

    top_cause: Slice | None = None
    direction: Direction = Direction.CANNOT_DETERMINE
    magnitude_pct: float | None = None
    abstained: bool = False
    abstention_reason: str | None = None
    flagged_disciplines: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class GroundTruth:
    """Truth-of-record for an incident.

    ``required_disciplines`` lists which discipline-flags the verdict MUST
    raise to pass. Empty set means no discipline requirements (only the
    other grade dimensions matter).

    ``notes`` is free-form rationale for humans reading the grade later.
    """

    kpi_shape: KpiShape
    true_cause: Slice | None
    true_direction: Direction
    true_magnitude_pct: float | None
    should_abstain: bool
    required_disciplines: frozenset[str] = field(default_factory=frozenset)
    notes: str = ""


@dataclass(frozen=True)
class Grade:
    """Per-dimension grade. ``None`` on a dimension means *not applicable*
    (e.g., cause_identified is None when ground truth says to abstain and
    the verdict correctly abstained — there is no cause to grade).
    """

    cause_identified: bool | None
    direction_correct: bool | None
    magnitude_within_tolerance: bool | None
    abstention_correct: bool
    disciplines_present: bool
    overall_pass: bool
    notes: tuple[str, ...]
    receipt: StageReceipt


def grade_verdict(
    *,
    verdict: Verdict,
    ground_truth: GroundTruth,
    magnitude_tolerance: float = DEFAULT_MAGNITUDE_TOLERANCE,
    package_version: str = __version__,
) -> Grade:
    """Pure-function grade. Always returns a ``Grade``; never raises on
    grade-able-but-failing verdicts. Raises only on truly malformed inputs
    (e.g., negative tolerance).
    """
    if magnitude_tolerance < 0:
        raise ValueError(f"magnitude_tolerance must be >= 0, got {magnitude_tolerance}")

    notes: list[str] = []
    abstention_correct = verdict.abstained == ground_truth.should_abstain

    if ground_truth.should_abstain:
        if verdict.abstained:
            cause_identified: bool | None = None
            direction_correct: bool | None = None
            magnitude_within_tolerance: bool | None = None
            notes.append("Ground truth required abstention; verdict correctly abstained.")
        else:
            cause_identified = False
            direction_correct = False
            magnitude_within_tolerance = False
            notes.append(
                "Ground truth required abstention but verdict attempted attribution."
            )
    else:
        if verdict.abstained:
            cause_identified = None
            direction_correct = None
            magnitude_within_tolerance = None
            notes.append(
                "Verdict abstained but ground truth had a determinate answer; "
                "treated as failing abstention dimension."
            )
        else:
            cause_identified = _slice_match(verdict.top_cause, ground_truth.true_cause)
            direction_correct = verdict.direction == ground_truth.true_direction
            magnitude_within_tolerance = _magnitude_match(
                verdict.magnitude_pct,
                ground_truth.true_magnitude_pct,
                magnitude_tolerance,
            )
            if not cause_identified:
                notes.append(
                    f"Cause mismatch: verdict={_slice_repr(verdict.top_cause)} "
                    f"truth={_slice_repr(ground_truth.true_cause)}"
                )
            if not direction_correct:
                notes.append(
                    f"Direction mismatch: verdict={verdict.direction.value} "
                    f"truth={ground_truth.true_direction.value}"
                )
            if magnitude_within_tolerance is False:
                notes.append(
                    f"Magnitude outside tolerance ({magnitude_tolerance}): "
                    f"verdict={verdict.magnitude_pct} truth={ground_truth.true_magnitude_pct}"
                )

    disciplines_present = ground_truth.required_disciplines.issubset(
        verdict.flagged_disciplines
    )
    if not disciplines_present:
        missing = sorted(
            ground_truth.required_disciplines - verdict.flagged_disciplines
        )
        notes.append(f"Missing required disciplines: {missing}")

    applicable_dims = [
        d for d in (cause_identified, direction_correct, magnitude_within_tolerance)
        if d is not None
    ]
    overall_pass = (
        abstention_correct
        and all(applicable_dims)
        and disciplines_present
    )

    receipt = _build_grade_receipt(
        verdict=verdict,
        ground_truth=ground_truth,
        magnitude_tolerance=magnitude_tolerance,
        cause_identified=cause_identified,
        direction_correct=direction_correct,
        magnitude_within_tolerance=magnitude_within_tolerance,
        abstention_correct=abstention_correct,
        disciplines_present=disciplines_present,
        overall_pass=overall_pass,
        notes=notes,
        package_version=package_version,
    )

    return Grade(
        cause_identified=cause_identified,
        direction_correct=direction_correct,
        magnitude_within_tolerance=magnitude_within_tolerance,
        abstention_correct=abstention_correct,
        disciplines_present=disciplines_present,
        overall_pass=overall_pass,
        notes=tuple(notes),
        receipt=receipt,
    )


def _slice_match(verdict_slice: Slice | None, truth_slice: Slice | None) -> bool:
    """True iff both are None or both have identical cuts."""
    if verdict_slice is None and truth_slice is None:
        return True
    if verdict_slice is None or truth_slice is None:
        return False
    return verdict_slice.cut == truth_slice.cut


def _slice_repr(s: Slice | None) -> str:
    if s is None:
        return "None"
    return "{" + ", ".join(f"{k}={v!r}" for k, v in s.cut) + "}"


def _magnitude_match(
    verdict_mag: float | None,
    truth_mag: float | None,
    tolerance: float,
) -> bool | None:
    """Both None → None (no magnitude to grade). One None → False (mismatch).
    Both present → |delta| ≤ tolerance.
    """
    if verdict_mag is None and truth_mag is None:
        return None
    if verdict_mag is None or truth_mag is None:
        return False
    return abs(verdict_mag - truth_mag) <= tolerance


def _build_grade_receipt(
    *,
    verdict: Verdict,
    ground_truth: GroundTruth,
    magnitude_tolerance: float,
    cause_identified: bool | None,
    direction_correct: bool | None,
    magnitude_within_tolerance: bool | None,
    abstention_correct: bool,
    disciplines_present: bool,
    overall_pass: bool,
    notes: list[str],
    package_version: str,
) -> StageReceipt:
    inputs: dict[str, Any] = {
        "verdict": _verdict_to_dict(verdict),
        "ground_truth": _ground_truth_to_dict(ground_truth),
        "magnitude_tolerance": magnitude_tolerance,
    }
    outputs: dict[str, Any] = {
        "cause_identified": cause_identified,
        "direction_correct": direction_correct,
        "magnitude_within_tolerance": magnitude_within_tolerance,
        "abstention_correct": abstention_correct,
        "disciplines_present": disciplines_present,
        "overall_pass": overall_pass,
    }
    payload: dict[str, Any] = {
        **inputs,
        **outputs,
        "notes": list(notes),
    }
    return StageReceipt(
        stage="verdict",
        stage_subtype="eval_grade",
        inputs_hash=stable_hash(inputs),
        outputs_hash=stable_hash(outputs),
        payload=payload,
        code_version=package_version,
        substrate_adapter_version="n/a",  # grader is substrate-agnostic
        timestamp=datetime.now(UTC),
    )


def _verdict_to_dict(v: Verdict) -> dict[str, Any]:
    return {
        "top_cause": list(v.top_cause.cut) if v.top_cause else None,
        "direction": v.direction.value,
        "magnitude_pct": v.magnitude_pct,
        "abstained": v.abstained,
        "abstention_reason": v.abstention_reason,
        "flagged_disciplines": sorted(v.flagged_disciplines),
    }


def _ground_truth_to_dict(gt: GroundTruth) -> dict[str, Any]:
    return {
        "kpi_shape": gt.kpi_shape.value,
        "true_cause": list(gt.true_cause.cut) if gt.true_cause else None,
        "true_direction": gt.true_direction.value,
        "true_magnitude_pct": gt.true_magnitude_pct,
        "should_abstain": gt.should_abstain,
        "required_disciplines": sorted(gt.required_disciplines),
        "notes": gt.notes,
    }


# Re-export asdict so callers can serialize a Grade for JSON dump.
__all__ = [
    "DEFAULT_MAGNITUDE_TOLERANCE",
    "Direction",
    "Grade",
    "GroundTruth",
    "KpiShape",
    "Verdict",
    "asdict",
    "grade_verdict",
]
