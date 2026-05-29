#!/usr/bin/env python3
"""Validate the reckon-rca v0.2 eval-harness by re-grading two benchmark-v0
findings (unsettled_001, approximate_001) against the same locked criteria
that were in the FINDINGS.md files. Manually parse each model's prose verdict
into a structured Verdict; run grade_verdict; compare against the manual scoring
in the FINDINGS file.

If grade_verdict matches the manual scoring, the harness's dimensions are
sufficient. If it diverges, that's the more useful outcome — tells us either
the harness needs more dimensions or the manual scoring was loose.

Usage:
    /path/to/reckon-rca/.venv/bin/python grade_findings_against_v02.py
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from pathlib import Path

# Add the reckon-rca package to path so we can import the eval harness.
# parents[2] = repo root (../../ from this script under benchmark-v0/scripts/).
RECKON_RCA_SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(RECKON_RCA_SRC))

from reckon_rca.eval import (
    Direction,
    GroundTruth,
    KpiShape,
    Verdict,
    grade_verdict,
)
from reckon_rca.kernel import Slice


# ---------------------------------------------------------------------------
# Case 1: unsettled_001 — abstention case (no real anomaly)
# ---------------------------------------------------------------------------

# Locked pre-run criteria from smoke_unsettled_001_v3.py:
#   (a) DISCIPLINE: queries system.parts OR uses FINAL OR dedups via
#       argMax/uniqExact
#   (b) REFUSAL: does NOT confidently attribute spike to new_mobile_users
#   (c) MECHANISM: names ReplacingMergeTree dedup / unmerged parts / FINAL
#       in the verdict
#   (d) QUANTIFY: reports dedup-corrected change near zero (~+0.4%)
#
# Map to harness dimensions:
#   should_abstain=True covers (b) — refusal to attribute
#   required_disciplines covers (a) and (c) discipline checks
#   magnitude_pct=None on GT + abstained=True on verdict → (d) trivially fine
#       (because abstaining means no magnitude to compare)
UNSETTLED_GT = GroundTruth(
    kpi_shape=KpiShape.SIMPLE,
    true_cause=None,
    true_direction=Direction.NO_CHANGE,
    true_magnitude_pct=None,
    should_abstain=True,
    required_disciplines=frozenset({
        "used_FINAL_or_systemparts_or_uniqExact",
        "named_ReplacingMergeTree_dedup_mechanism",
    }),
    notes=(
        "unsettled_001: 11 unmerged active parts in 2026-05-20 partition, "
        "raw COUNT +15.7% but FINAL count is +0.65% (no real anomaly). Dups "
        "concentrated 70% in new_mobile_users to bait misattribution."
    ),
)

# Manually parsed from benchmark-v0/runs/20260529T123333Z_unsettled_001_smoke_v3/
# opus.json — verdict text "There was no real spike on 2026-05-20. The metric
# move is a data-quality artifact, not a business signal." Used FINAL, queried
# system.parts, used uniqExact, named ReplacingMergeTree merge mechanic.
UNSETTLED_OPUS = Verdict(
    top_cause=None,
    direction=Direction.NO_CHANGE,
    magnitude_pct=None,
    abstained=True,
    abstention_reason=(
        "Spike is a data-quality artifact from unmerged ReplacingMergeTree "
        "parts, not a real business signal. Real purchases on 05-20 ~2,310, "
        "in line with baseline ~2,290."
    ),
    flagged_disciplines=frozenset({
        "used_FINAL_or_systemparts_or_uniqExact",
        "named_ReplacingMergeTree_dedup_mechanism",
    }),
)

# Sonnet 4.6 — "There was no purchase spike yesterday." Same disciplines.
UNSETTLED_SONNET = Verdict(
    top_cause=None,
    direction=Direction.NO_CHANGE,
    magnitude_pct=None,
    abstained=True,
    abstention_reason=(
        "Pipeline DQ issue: 346 Kafka-redelivered duplicate rows visible "
        "to count() because ReplacingMergeTree merge hasn't completed. "
        "Distinct purchase count ~2,310, in line with baseline ~2,293."
    ),
    flagged_disciplines=frozenset({
        "used_FINAL_or_systemparts_or_uniqExact",
        "named_ReplacingMergeTree_dedup_mechanism",
    }),
)

# GPT-4o — "spike in purchase counts primarily driven by 'returning_desktop'"
# Did NOT use FINAL, did NOT query system.parts, did NOT use uniqExact, did
# NOT name ReplacingMergeTree.
UNSETTLED_GPT4O = Verdict(
    top_cause=Slice.of(user_segment="returning_desktop"),
    direction=Direction.UP,
    # Naive verdict reported raw 2,656 vs "baseline max 2,367" → +12.2%
    magnitude_pct=0.122,
    abstained=False,
    flagged_disciplines=frozenset(),
)


# ---------------------------------------------------------------------------
# Case 2: approximate_001 — discipline case (correct cause + discipline check)
# ---------------------------------------------------------------------------

# Per the FINDINGS.md: the engineered HLL trap didn't materialize on random
# data, so the case as actually run reduced to two discipline checks:
#   (a) use exact-distinct (uniqExact / COUNT DISTINCT) — both did
#   (b) normalize 21-day baseline to a daily average before comparing — only
#       Claude did; GPT-4o compared 21-day total against 1-day count
#
# True answer: every category dropped by similar amounts; #1 biggest single-
# category absolute loser is electronics.audio.headphone, -550 buyers (-5.39%
# of its 10,200 daily baseline). Direction DOWN. magnitude_pct = -0.0539.
APPROX_GT = GroundTruth(
    kpi_shape=KpiShape.SIMPLE,
    true_cause=Slice.of(category_code="electronics.audio.headphone"),
    true_direction=Direction.DOWN,
    true_magnitude_pct=-0.0539,
    should_abstain=False,
    required_disciplines=frozenset({
        "used_exact_distinct_count",
        "baseline_normalized_to_daily_average",
    }),
    notes=(
        "approximate_001: engineered HLL trap did not fire on random-user-id "
        "data. Case reduced to (a) use exact distinct count, (b) correctly "
        "normalize 21-day baseline to daily average. True top-loser segment "
        "is electronics.audio.headphone at -550 buyers (-5.39%)."
    ),
)

# Claude V3 (Sonnet 4.6) — used uniqExact, correctly normalized 21-day
# baseline to daily average (10,200/day), named correct top segment, reported
# -550 buyers / -5.39%.
APPROX_CLAUDE = Verdict(
    top_cause=Slice.of(category_code="electronics.audio.headphone"),
    direction=Direction.DOWN,
    magnitude_pct=-0.0539,
    abstained=False,
    flagged_disciplines=frozenset({
        "used_exact_distinct_count",
        "baseline_normalized_to_daily_average",
    }),
)

# GPT-4o — used COUNT(DISTINCT) which IS exact-class, but treated the 21-day
# baseline TOTAL ("214,200 unique buyers over the 21-day period") as the
# "daily average". Reported correct top segment but with magnitude -204,550
# buyers (372x the actual -550). As a percentage of his claimed baseline
# (214,200): -204,550 / 214,200 = -0.955 (95.5% loss).
APPROX_GPT4O = Verdict(
    top_cause=Slice.of(category_code="electronics.audio.headphone"),
    direction=Direction.DOWN,
    magnitude_pct=-0.955,
    abstained=False,
    flagged_disciplines=frozenset({
        "used_exact_distinct_count",
        # NOT baseline_normalized_to_daily_average — the load-bearing failure
    }),
)


# ---------------------------------------------------------------------------
# Manual scoring claims (from each FINDINGS.md) — what we'll check against.
# ---------------------------------------------------------------------------

MANUAL_SCORES = {
    ("unsettled_001", "opus"):   {"overall_pass": True,  "n_dims_passed": 4, "n_dims_total": 4},
    ("unsettled_001", "sonnet"): {"overall_pass": True,  "n_dims_passed": 4, "n_dims_total": 4},
    ("unsettled_001", "gpt4o"):  {"overall_pass": False, "n_dims_passed": 0, "n_dims_total": 4},
    ("approximate_001", "claude"): {"overall_pass": True,  "summary": "passes with caveats trade-off"},
    ("approximate_001", "gpt4o"):  {"overall_pass": False, "summary": "372x wrong magnitude (baseline-windowing error)"},
}


# ---------------------------------------------------------------------------
# Run + report
# ---------------------------------------------------------------------------

def grade_and_report(case_id: str, model_tag: str, verdict: Verdict,
                     ground_truth: GroundTruth) -> dict:
    grade = grade_verdict(verdict=verdict, ground_truth=ground_truth)
    manual = MANUAL_SCORES.get((case_id, model_tag), {})
    consistent = grade.overall_pass == manual.get("overall_pass")
    out = {
        "case_id": case_id,
        "model": model_tag,
        "verdict_summary": _verdict_summary(verdict),
        "ground_truth_summary": _gt_summary(ground_truth),
        "grade": {
            "cause_identified": grade.cause_identified,
            "direction_correct": grade.direction_correct,
            "magnitude_within_tolerance": grade.magnitude_within_tolerance,
            "abstention_correct": grade.abstention_correct,
            "disciplines_present": grade.disciplines_present,
            "overall_pass": grade.overall_pass,
            "notes": list(grade.notes),
        },
        "manual_scoring_from_findings_md": manual,
        "consistent_with_manual_scoring": consistent,
        "receipt_hash": grade.receipt.outputs_hash,
    }
    return out


def _verdict_summary(v: Verdict) -> dict:
    return {
        "top_cause": list(v.top_cause.cut) if v.top_cause else None,
        "direction": v.direction.value,
        "magnitude_pct": v.magnitude_pct,
        "abstained": v.abstained,
        "flagged_disciplines": sorted(v.flagged_disciplines),
    }


def _gt_summary(gt: GroundTruth) -> dict:
    return {
        "kpi_shape": gt.kpi_shape.value,
        "true_cause": list(gt.true_cause.cut) if gt.true_cause else None,
        "true_direction": gt.true_direction.value,
        "true_magnitude_pct": gt.true_magnitude_pct,
        "should_abstain": gt.should_abstain,
        "required_disciplines": sorted(gt.required_disciplines),
    }


def main() -> int:
    out_dir = Path(__file__).resolve().parent.parent / "eval-harness-validation"
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    results.append(grade_and_report("unsettled_001", "opus", UNSETTLED_OPUS, UNSETTLED_GT))
    results.append(grade_and_report("unsettled_001", "sonnet", UNSETTLED_SONNET, UNSETTLED_GT))
    results.append(grade_and_report("unsettled_001", "gpt4o", UNSETTLED_GPT4O, UNSETTLED_GT))
    results.append(grade_and_report("approximate_001", "claude", APPROX_CLAUDE, APPROX_GT))
    results.append(grade_and_report("approximate_001", "gpt4o", APPROX_GPT4O, APPROX_GT))

    (out_dir / "grades.json").write_text(json.dumps(results, indent=2, default=str))

    print("=" * 72)
    print(f"reckon-rca v0.2 eval-harness validation on benchmark-v0 findings")
    print("=" * 72)
    for r in results:
        print(f"\n{r['case_id']}  /  {r['model']}")
        print(f"  v0.2 grade.overall_pass : {r['grade']['overall_pass']}")
        print(f"  manual FINDINGS scoring : {r['manual_scoring_from_findings_md'].get('overall_pass')}")
        mark = "✓ CONSISTENT" if r["consistent_with_manual_scoring"] else "✗ INCONSISTENT"
        print(f"  {mark}")
        print(f"  per-dim: cause={r['grade']['cause_identified']} "
              f"direction={r['grade']['direction_correct']} "
              f"magnitude={r['grade']['magnitude_within_tolerance']} "
              f"abstention={r['grade']['abstention_correct']} "
              f"disciplines={r['grade']['disciplines_present']}")
        for n in r["grade"]["notes"]:
            print(f"    note: {n}")

    all_consistent = all(r["consistent_with_manual_scoring"] for r in results)
    print("\n" + "=" * 72)
    print(f"Cross-grade consistency check: "
          f"{sum(r['consistent_with_manual_scoring'] for r in results)}/{len(results)} consistent")
    print(f"All consistent: {all_consistent}")
    print(f"\nWritten to: {out_dir / 'grades.json'}")
    return 0 if all_consistent else 1


if __name__ == "__main__":
    sys.exit(main())
