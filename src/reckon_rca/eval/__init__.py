"""Eval-harness: grade LLM-based RCA tools against deterministic ground truth.

The kernel produces ground truth (ranked candidates, decompositions, flags).
The LLM-under-test produces a verdict (in any form). This module converts a
structured ``Verdict`` + a structured ``GroundTruth`` into a structured
``Grade`` — bool dimensions for cause-identification, direction,
magnitude, abstention, and any required disciplines.

This is the survival-segment use case from STATUS-2026-05-29.md §5: use
the kernel as a quality gate for OTHER LLM-based RCA tools (gold-set
construction, model-upgrade regression testing, continuous eval pipelines).

Free-form prose verdicts must be parsed into a ``Verdict`` before grading;
a parse helper using an LLM extractor is not shipped in v0.2 — bring your
own parser. The deterministic grader is what's load-bearing.
"""

from reckon_rca.eval.grader import (
    Direction,
    Grade,
    GroundTruth,
    KpiShape,
    Verdict,
    grade_verdict,
)

__all__ = [
    "Direction",
    "Grade",
    "GroundTruth",
    "KpiShape",
    "Verdict",
    "grade_verdict",
]
