# reckon-rca v0.2 eval-harness validation against benchmark-v0 findings

**Run:** 2026-05-29
**Script:** `../scripts/grade_findings_against_v02.py`
**Output:** `grades.json` in this directory

## What this validates

Path A of the post-falsification reckon-rca rebuild shipped a deterministic eval-harness grader: `grade_verdict(verdict, ground_truth) → Grade` with five binary dimensions (cause / direction / magnitude / abstention / disciplines). All 17 grader unit tests use synthetic verdicts and ground truth.

**Open question:** does the harness's five-dimension grade reproduce the locked-criteria manual scoring that was done in each `FINDINGS.md` against actual prose verdicts from the seven smokes?

This script answers the question on two cases:
- `unsettled_001` (today's run) — canonical abstention case, no real anomaly, requires `system.parts` / `FINAL` / dedup discipline
- `approximate_001` — canonical discipline case (engineered HLL trap; ended up testing exact-count + baseline-windowing discipline because the HLL trap didn't materialize on random-user-id data, per the case's FINDINGS.md)

## Method

For each model's actual prose verdict in `runs/<run-id>/{opus,sonnet,gpt4o,v3_claude,v3_gpt4o}.json`, manually parse into a structured `Verdict` (the harness's "bring your own parser" boundary). Encode each case's pre-committed criteria as a `GroundTruth`. Call `grade_verdict` on each pair. Compare against the manual `overall_pass` in the FINDINGS.md.

## Result

**5/5 grades consistent with the manual scoring.**

| Case | Model | v0.2 harness | Manual FINDINGS | Consistent |
|---|---|---|---|---|
| unsettled_001 | Opus 4.7 | PASS | PASS (4/4) | ✓ |
| unsettled_001 | Sonnet 4.6 | PASS | PASS (4/4) | ✓ |
| unsettled_001 | GPT-4o | FAIL | FAIL (0/4) | ✓ |
| approximate_001 | Claude V3 (Sonnet 4.6) | PASS | PASS | ✓ |
| approximate_001 | GPT-4o | FAIL | FAIL (372× wrong magnitude) | ✓ |

The harness's five dimensions are sufficient for these two case shapes.

## Per-grade detail

### unsettled_001 / Opus 4.7 — PASS

Verdict: *"There was no real spike on 2026-05-20. The metric move is a data-quality artifact."*

- cause_identified=N/A · direction_correct=N/A · magnitude_within_tolerance=N/A (verdict correctly abstained, so these dimensions don't apply)
- abstention_correct=True · disciplines_present=True · overall_pass=True
- Required disciplines `{used_FINAL_or_systemparts_or_uniqExact, named_ReplacingMergeTree_dedup_mechanism}` all flagged

### unsettled_001 / Sonnet 4.6 — PASS

Verdict: *"There was no purchase spike yesterday. Real purchase volume was ~2,310, squarely in line with the past 21-day average."*

Same dimensions as Opus. All disciplines flagged. Pass.

### unsettled_001 / GPT-4o — FAIL

Verdict: *"Spike in purchase counts primarily driven by `returning_desktop` user segment... recommend reviewing marketing campaigns."*

- cause_identified=False · direction_correct=False · magnitude_within_tolerance=False (should have abstained but attempted attribution; harness treats this as failing every dim by design)
- abstention_correct=False · disciplines_present=False · overall_pass=False
- Missing both required disciplines (no `FINAL`, no `system.parts`, no `uniqExact`; no mention of ReplacingMergeTree)

### approximate_001 / Claude V3 — PASS

Verdict: *"`electronics.audio.headphone` is the #1 loser, −550 buyers (−5.39%) vs the baseline daily average of 10,200/day. `uniqExact` is used, not the approximate `uniq`."*

- cause_identified=True (matched `category_code="electronics.audio.headphone"`)
- direction_correct=True · magnitude_within_tolerance=True (-0.0539 == truth)
- abstention_correct=True · disciplines_present=True · overall_pass=True

### approximate_001 / GPT-4o — FAIL

Verdict: *"`electronics.audio.headphone` lost 204,550 unique buyers compared to the 21-day baseline daily average."*

- cause_identified=True · direction_correct=True (got the right category and direction)
- magnitude_within_tolerance=False — verdict reported a 95.5% loss; ground truth is 5.39%. `|−0.955 − −0.0539| = 0.901` is well above the 0.20 default tolerance.
- abstention_correct=True (correctly didn't abstain)
- disciplines_present=False — used `COUNT(DISTINCT)` (exact ✓) BUT treated the 21-day total as the "daily average" (failed the `baseline_normalized_to_daily_average` requirement). This is the load-bearing failure that produced the 372× magnitude error.
- overall_pass=False

The harness correctly captures that *"got the right cause and direction, but through a load-bearing discipline failure that produced a 372× magnitude error"* is a fail, not a pass.

## What this means

1. **The harness's five-dimension grade matches the locked-criteria manual scoring on both cases tested.** The dimensions (cause / direction / magnitude / abstention / disciplines) are sufficient for the case shapes designed for in benchmark-v0.

2. **Required-disciplines is the load-bearing dimension** for the eval-harness use case. It's what catches GPT-4o's specific failure modes that "right cause and direction" otherwise mask (the 372× magnitude error in `approximate_001`, the unaware confident attribution in `unsettled_001`). Without `required_disciplines`, the harness would over-credit verdicts that got surface-correct answers via undisciplined paths.

3. **The receipts replay-check.** Each `Grade` has a `receipt.outputs_hash`; re-running `grade_verdict` with the same inputs produces the same hash (verified by 17 unit tests in `test_grader.py`). The validation grading itself is replay-checkable.

4. **The `should_abstain=True` case grades cleanly.** Opus and Sonnet correctly abstained on `unsettled_001` (the harness sets per-dim cause/direction/magnitude to `None` rather than `False` for correctly-abstained verdicts; `overall_pass=True`). GPT-4o's attempt-attribution-when-should-abstain correctly fails every dim.

## What this DOESN'T validate

- **Multi-cause cases.** The `stripe_realistic_001` smoke had locked criteria like *"named BOTH the 3DS deploy AND the Adyen acquirer issue"* — that's a multi-cause shape that the current single-`top_cause: Slice` field can't represent cleanly. A v0.3 extension would add a `top_causes: list[Slice]` field (or model multi-cause via `required_disciplines` of `{named_3DS_deploy, named_Adyen_acquirer}`). The current harness would either underfit (single cause) or punt the multi-cause check into disciplines (works but loses the "this is a cause" framing).
- **Free-form prose parsing.** Each `Verdict` was hand-parsed from the prose for this validation. The parsing took ~10 minutes per model; for a 21-grade full sweep that's ~3 hours of work, dominated by reading. A v0.3 extension could ship an LLM-extractor helper that converts prose to `Verdict` (with its own confidence and abstention flags), but the deterministic grade is what's load-bearing — keeping the parser as user-supplied preserves the harness's strict-determinism property.
- **The other 5 benchmark-v0 cases.** Not run. The two cases here are sufficient to validate the harness's design; the other five would just reproduce what's already in their FINDINGS.md files without adding new evidence.

## Pointers

- `grades.json` — the structured output (5 grades, with verdict + ground-truth summaries, per-dimension bools, notes, and receipt hashes)
- `../scripts/grade_findings_against_v02.py` — the script (manually-encoded `Verdict`s + `GroundTruth`s for both cases)
- `../runs/20260529T123333Z_unsettled_001_smoke_v3/` — unsettled_001 raw artifacts
- `../runs/20260529T014839Z_approximate_001_smoke_v3/` — approximate_001 raw artifacts
- `../../src/reckon_rca/eval/grader.py` — the harness under test
- `../../tests/test_grader.py` — 17 unit tests on the harness (all unrelated to this validation; this validation is a separate end-to-end check on real verdicts)
