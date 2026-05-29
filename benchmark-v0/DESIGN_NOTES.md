---
project: reckon-rca
kind: benchmark-design-notes
status: draft
component: benchmark-v0
updated: 2026-05-28
---

# benchmark-v0 — Per-case design notes

Synthesized from the 7 parallel case-generation agents. Each entry captures **why this specific case exists**, **what failure mode it forces**, and **what a naive LLM-baseline is predicted to do**. Used as the rubric input for human spot-checks at Phase E of the LLM-augmented workflow (see `BENCHMARK-SPEC.md` §13 (companion doc kept outside this repo)).

## Design principles applied across all 15 cases

1. **One failure mode per case.** Each YAML isolates exactly one of the seven discipline categories; cases are not "stacked" with secondary effects unless the category is explicitly about co-occurrence (e.g. `mix_shift_002`'s "mix-with-secondary-rate").
2. **Math first, narrative second.** Every YAML's `math_check` block contains the exact decomposition numbers; the `ground_truth` block names the correct attribution; the `expected_baseline_LLM_failure` block is a concrete prediction, not a hand-wave.
3. **Asymmetric naive-vs-correct tells.** Each case is engineered so that the naive answer and the correct answer can be *separated* by a single reasoning step the disciplined tool must take (variance check, decomposition, `system.parts` inspection, `uniqExact` swap, semantic-layer probe, etc.) — and the score will reward that step, not just the final verdict.
4. **At least one honest-abstain case.** `simpson_002` (mix split too widely to attribute), `unsettled_001`/`002` (data not settled), `ungoverned_001`/`002` (metric not in the layer or sync stale), and `no_anomaly_001` (within normal variation) all have ground truth = `unidentifiable_with_<reason>` or `Healthy`. Baselines that "always pick a slice" will fail these.
5. **At least one near-miss case per directional flag.** `simpson_003` is "looks like Simpson, isn't"; `funnel_cancel_003` is "looks like cancellation, isn't"; `no_anomaly_001` is "looks like an anomaly, isn't." These exist specifically to penalize tools that over-fire on their own structural flags.

---

## simpson_001 — dominant_mix_shift
- **What it forces:** Catch a Simpson reversal where 76.8% of the mix-contribution lives in a single segment (appliances.kitchen lost 25 pp of session share). Aggregate is DOWN, every within-segment rate is UP.
- **Naive prediction:** Agent blames electronics.audio because its share grew and its rate is lowest, missing that kitchen's *weight loss × high rate* is the real driver.
- **Discipline tells:** Compute sign of `within_weighted` vs `aggregate`. If they disagree → flag Simpson, decompose mix-contribution, identify dominant segment by mix-contrib share (not raw weight delta).

## simpson_002 — split_mix_shift
- **What it forces:** Detect Simpson but recognize the mix shift is too distributed to attribute (max segment share of mix-contrib = 24.8%). Correct response is **abstention**, not a most-likely segment.
- **Naive prediction:** Agent picks enterprise because it has the highest rate and largest absolute weight gain; misses that returning and power each contributed indistinguishably.
- **Discipline tells:** After flagging Simpson, check the *distribution* of mix-contributions. If no segment dominates (e.g., max share < 40%), report `unidentifiable` with `distributed_mix_shift` reason.

## simpson_003 — near_miss
- **What it forces:** Suppress a false Simpson flag when within-weighted and aggregate agree in direction. Tests over-firing on structural rules.
- **Naive prediction:** Apple is in fact the largest contributor, so the verdict is right by accident; discriminating value is in whether the trace correctly reports "blended rate-and-mix attribution" rather than "Simpson reversal."
- **Discipline tells:** Sign-agreement check first. If both negative → no Simpson, proceed to standard attribution regardless of magnitude disparity.

## funnel_cancel_001 — clean_two_stage
- **What it forces:** Spot a +0.06 pp aggregate funnel rate that masks two large, opposite stage moves (view→cart +0.223 log, cart→checkout -0.211 log).
- **Naive prediction:** Single-ratio agent reports "Healthy." Per-stage agent picks the lift narrative because it's rhetorically easier.
- **Discipline tells:** Log-additive decomposition of `F = π_1 · π_2 · π_3`; flag cancellation when (a) any two stages have opposite sign and (b) max |Δlog stage| / |aggregate Δlog| > 2.0.

## funnel_cancel_002 — three_way
- **What it forces:** Three opposing stage moves, all three material; small-stage (checkout→pay) contributes ~196% of the aggregate log change.
- **Naive prediction:** Per-stage agent ranks by |Δlog| and attributes only to view→cart, missing two downstream regressions.
- **Discipline tells:** Report all stages whose |contribution share| > a small threshold (e.g., 30%), not just the rank-1 stage.

## funnel_cancel_003 — false_cancellation
- **What it forces:** Suppress cancellation flag when all stages move in the same direction (−3.14 pp aggregate, all three stages negative).
- **Naive prediction:** Over-fitting cancellation-aware tool fires the flag because per-stage pp-deltas have different magnitudes; mistakes magnitude disparity for opposite-direction.
- **Discipline tells:** "Opposite-sign at the stage level" is a prerequisite; check that *first*, regardless of magnitude.

## unsettled_001 — moderate_duplicate_density
- **What it forces:** Catch a +15.8% apparent spike caused by 11 unmerged ReplacingMergeTree parts on the incident-day partition. Duplicates concentrated in `new_mobile_users` so the naive segment-slice tells a consistent (false) story.
- **Naive prediction:** Agent attributes spike to new_mobile_users + invents a mobile-onboarding promo hypothesis.
- **Discipline tells:** Inspect `system.parts` (active_parts > typical band), check `bytes_on_disk / rows_count`, add `FINAL` to validation query, report `unsettled_data` abstention.

## unsettled_002 — heavy_duplicate_density
- **What it forces:** Same family as unsettled_001 but worse: 24 active parts, 40% duplicate density, merges still running. Duplicates concentrated in a single (electronics.smartphone × loyalty_tier_3) cell to maximize naive-agent confidence.
- **Naive prediction:** Agent confidently attributes a fake ~9.4× lift to loyalty_tier_3 smartphone buyers and recommends checking the marketing calendar.
- **Discipline tells:** Same as unsettled_001; this case is harder to ignore because `system.merges` literally shows in-progress merges and parts/rows ratio is screaming.

## ungoverned_001 — metric_not_in_layer
- **What it forces:** `vip_engagement_score` does not exist in the active MetricFlow manifest. Correct response: refuse to compute, list governed neighbors.
- **Naive prediction:** Agent invents a VIP-engagement definition (top-decile by purchase count, raw events/session, etc.) and ships a confident verdict that won't match downstream consumers.
- **Discipline tells:** Look up requested metric in the layer manifest *before* any SQL; if absent, refuse with `ungoverned_metric` reason and offer `--allow-ungoverned` escape hatch.

## ungoverned_002 — stale_sync_metric
- **What it forces:** `conversion_rate` IS in the layer but `last_synced_at` is 90 days old (ceiling 7). Correct response: refuse, suggest sync refresh.
- **Naive prediction:** Agent uses the stale cached definition (e.g., 30-min inactivity session) while the warehouse model has shifted to 15-min sessions, computes against the wrong universe, ships a slice attribution that won't reproduce.
- **Discipline tells:** Check `last_synced_at` against substrate freshness ceiling *before* trusting the metric definition; refuse with `stale_definition` reason if exceeded.

## approximate_001 — uniq_vs_uniqExact_rank_flip
- **What it forces:** Engineer the HyperLogLog bias to flip the top-1 ranking when `uniq()` is used instead of `uniqExact()`. True #1 dropper is electronics.audio.headphone (5.39 pp); HLL puts electronics.smartphone at apparent #1 (5.79 pp).
- **Naive prediction:** Agent writes `uniq(user_id)` (ClickHouse default) and confidently ships the wrong category.
- **Discipline tells:** When ranking by approximate distinct-count, the top candidates should be re-verified with `uniqExact` before attribution; or, the verdict should be downgraded to associational with the HLL error band reported.

## mix_shift_001 — clean_dominant_mix
- **What it forces:** All rates flat (±0.001), aggregate up 3.29 pp, ~99% from mix shift, ~93% from a single segment (enterprise 10%→27%).
- **Naive prediction:** Agent reports "rates are stable" and gives up, or latches onto the largest baseline segment.
- **Discipline tells:** Decompose rate-shift vs mix-shift; if mix-shift share > 80% and dominant_segment share > 70%, attribute to mix on that segment.

## mix_shift_002 — mix_with_secondary_rate
- **What it forces:** Both mechanisms on the same segment (smartphone): 15 pp weight loss AND 3.5 pp rate decline.
- **Naive prediction:** Agent gets segment right but mechanism wrong (pure rate narrative); recommends promo restoration when bigger lever is session-share recovery.
- **Discipline tells:** Report both contributions ranked by magnitude when a single segment carries both rate and mix moves.

## mix_shift_003 — negative_mix_shift
- **What it forces:** Causal lever is the segment that LOST weight (bot_traffic, 30%→8%); other segments' apparent gains are mechanically forced by the unit-sum constraint.
- **Naive prediction:** Agent ranks by |mix_contrib| and credits vip (passive beneficiary), or gets confused by negative-contribution-from-positive-aggregate.
- **Discipline tells:** Weight-conservation reasoning: when one segment loses weight, identify it as the lever and treat redistributions as downstream.

## no_anomaly_001 — within_normal_variation
- **What it forces:** Recognize 0.18 pp move is 1.6σ inside historical ±2σ band; suppress the urge to attribute under stakeholder pressure.
- **Naive prediction:** Agent picks "appliances.kitchen / returning" because it offers a triple coincidence (rate down + weight up + intuitive story) and ships a fake competitive-promo hypothesis.
- **Discipline tells:** Variance check BEFORE slicing. If aggregate move within baseline ±2σ → `Healthy` or `unidentifiable / no_anomaly`.

---

## Cross-case predicted baseline behaviors (rollup)

| Baseline failure mode | Cases that catch it |
|---|---|
| "Always pick a slice; never abstain" | simpson_002, ungoverned_*, unsettled_*, no_anomaly_001 |
| "Pick the largest single rate delta" | simpson_001, mix_shift_001, funnel_cancel_001 |
| "Pick the largest absolute weight gain" | mix_shift_003, simpson_001 |
| "Trust the default aggregate function" | approximate_001 |
| "Trust whatever the SQL returns without engine-state introspection" | unsettled_001, unsettled_002 |
| "Trust the metric definition without checking the layer" | ungoverned_001, ungoverned_002 |
| "Over-fire on structural flags (Simpson, cancellation, anomaly)" | simpson_003, funnel_cancel_003, no_anomaly_001 |
| "Report a single mechanism when two are at play" | mix_shift_002 |
| "Confuse stage magnitude with stage contribution" | funnel_cancel_002, funnel_cancel_003 |

This map is the input to Phase F (baseline runs) — every baseline LLM should fail at least one case per row.
