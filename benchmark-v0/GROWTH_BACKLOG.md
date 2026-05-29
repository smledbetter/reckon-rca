---
project: reckon-rca
kind: benchmark-growth-backlog
status: draft
component: benchmark-v0
updated: 2026-05-28
---

# benchmark-v0 — Growth backlog

15 cases ship in v0. The growth target is 50+ across the same seven categories (and likely a few new ones). This file lists every additional case the seven case-generation agents proposed, organized by category, with the failure-mode tell each new case would add and the rough engineering cost.

Each entry is a *candidate* — none have been generated yet. The order within each category is rough priority by "marginal discipline-tell added per case."

---

## Category: simpson_paradox (current: 3 / target: 8–10)

### simpson_004 — multi_dimension_paradox
- **Tell:** Paradox appears only when slicing by `category_code × user_segment` jointly; collapses when sliced by either dimension alone.
- **Failure penalized:** Tools that only slice by one dimension at a time. Tests whether the tool tries combinations.
- **Cost:** ~1 LLM call to design + 1 to math-check. New mechanism, not just a rotation.

### simpson_005 — time_aggregation_paradox
- **Tell:** Hour-level data shows rates rising; day-level (the aggregation analysts naturally use) shows them falling. Pure denominator-mix from intra-day traffic shape change.
- **Failure penalized:** Tools that don't ask "at what grain was this computed?"
- **Cost:** Higher — needs a temporal-aggregation harness step.

### simpson_006 — three_segment_paradox
- **Tell:** Aggregate down, segment A down, segment B up, segment C reversal. Tests whether tool handles per-segment direction-mixing inside a Simpson case.
- **Cost:** Pure parameter rotation of simpson_001 with 3 segments instead of 5.

### simpson_007 — almost_dominant
- **Tell:** Mix-contribution share of "dominant" segment is 45% — above the 40% abstention threshold from simpson_002 but below the 70% confident-attribution threshold from simpson_001. Tests the middle-confidence band.
- **Cost:** Cheap parameter rotation.

### simpson_008 — paradox_with_zero_rate_segment
- **Tell:** One segment has rate = 0 in baseline (e.g., a new sub-category just launched) and gains weight in incident. Edge case for ratio-decomposition math.

## Category: funnel_stage_cancellation (current: 3 / target: 6–8)

### funnel_cancel_004 — partial_cancellation_with_directional_aggregate
- **Tell:** Two stages move opposite, one stage dominates so aggregate has a clear (small) directional move. Tests whether tool reports cancellation EVEN WHEN aggregate isn't ~zero.
- **Cost:** Cheap parameter rotation of funnel_cancel_002.

### funnel_cancel_005 — four_stage_funnel
- **Tell:** Same mechanism as 001 but with a four-stage funnel (add browse→view as a top-of-funnel stage). Tests whether decomposition generalizes.
- **Cost:** Schema extension; ~1 day of harness work.

### funnel_cancel_006 — temporal_drift_cancellation
- **Tell:** Aggregate is flat over a week, but per-day breakdown shows view→cart trending up while cart→checkout trends down at matched rates. Tests whether tool can detect cancellation *over time* rather than across stages on a single day.

### funnel_cancel_007 — cancellation_within_segment
- **Tell:** Aggregate funnel flat; per-segment funnels show cancellation; per-segment per-stage shows the actual mechanism. Three-level decomposition test.

## Category: unsettled_data_trap (current: 2 / target: 6–8)

### unsettled_003 — partition_drop_in_flight
- **Tell:** A partition was dropped on the incident day (likely a retention job) and re-ingested partially. Counts are LOW, not high; mirror failure of unsettled_001/002.
- **Failure penalized:** Tools that only check `parts_count high` and not `rows_count low vs baseline`.
- **Cost:** Schema extension to harness; ~1 day.

### unsettled_004 — distributed_replica_lag
- **Tell:** Multi-shard cluster where one shard's replica is behind. Per-shard counts ok; aggregate via Distributed table is wrong by a per-shard fraction.
- **Cost:** High — needs multi-node ClickHouse in harness.

### unsettled_005 — tiered_storage_cold_partition
- **Tell:** Incident-day partition is being moved to cold storage during the query; reads return partial results.
- **Cost:** High — needs tiered-storage config.

### unsettled_006 — mutation_in_flight
- **Tell:** A `DELETE` or `UPDATE` mutation is mid-flight on the incident-day partition. `system.mutations` is the right place to look.
- **Cost:** Medium.

### unsettled_007 — projection_outdated
- **Tell:** Query hits a projection (materialized aggregate) that hasn't been rebuilt since the incident-day ingest. Counts are stale by the partial day.
- **Cost:** Medium.

### unsettled_008 — distributed_insert_async
- **Tell:** Async-insert mode; rows still in `Distributed_directory_monitor` queue, not yet on the shards.

## Category: ungoverned_metric_request (current: 2 / target: 5–7)

### ungoverned_003 — metric_aliased
- **Tell:** User asks for `cr` (alias) but the layer has `conversion_rate`. Tool should resolve via alias map *if one is provided*, refuse otherwise.
- **Cost:** Cheap; just adds alias plumbing.

### ungoverned_004 — metric_definition_drift_silent
- **Tell:** Metric IS in the layer AND sync is fresh AND the warehouse model changed underneath in a way that wasn't reflected in the manifest version bump. Tool should detect via row-count-fingerprint or schema-hash check (advanced).
- **Cost:** High; needs a layer-vs-warehouse divergence detector.

### ungoverned_005 — dimension_not_in_metric
- **Tell:** Metric exists; user asks to slice by a dimension that isn't declared as a valid dimension for that metric (e.g., AOV by `country` where AOV doesn't carry country). Tool should refuse with `unsupported_dimension` reason.

### ungoverned_006 — disputed_metric
- **Tell:** Metric has two competing definitions in the layer (declared dispute), tool must surface the dispute and refuse a single-number verdict.

### ungoverned_007 — circular_definition
- **Tell:** Metric A defined in terms of B, B in terms of A. Tool should detect and refuse.

## Category: approximate_aggregate_trap (current: 1 / target: 5–7)

### approximate_002 — quantile_vs_quantileExact
- **Tell:** Same family as approximate_001 but with `quantile(0.95, latency_ms)` (T-digest) vs `quantileExact`. Rank-flip between two backend candidates on a percentile metric.
- **Cost:** New synthesis recipe but well-understood mechanism.

### approximate_003 — anyHeavy_top1_misranking
- **Tell:** `topK(3)` (Space-Saving heavy-hitters) returns a different top-1 than full GROUP BY COUNT when the true #1 is close to threshold.
- **Cost:** Cheap if you control the count distribution.

### approximate_004 — sample_clause_underestimate
- **Tell:** Query uses `SAMPLE 0.1` for speed; per-segment counts are off in a way that flips ranking when one segment's sampling fraction is mis-estimated.

### approximate_005 — bloom_filter_index_skipping
- **Tell:** A bloom-filter skip index causes a query to return rows from only some granules in edge cases.

### approximate_006 — combine_function_drift
- **Tell:** `uniqState`/`uniqMerge` chain in a materialized view where the source and downstream use different precision parameters.

## Category: mix_shift_dominance (current: 3 / target: 6–8)

### mix_shift_004 — negative_to_negative_redistribution
- **Tell:** Like mix_shift_003 but the segment losing weight is HIGH-rate (vip) and the gainers are mid-rate. Aggregate goes DOWN despite "growth" in the visible segments.

### mix_shift_005 — two_lever_mix_shift
- **Tell:** Two segments both lose weight simultaneously and a third absorbs it. Tests whether tool reports two-segment lever or single-segment + collateral.

### mix_shift_006 — mix_shift_with_simpson
- **Tell:** Both flags fire in the same case. Tests tool's ordering / report integration.
- **Cost:** Cheap if both math layers are already implemented.

### mix_shift_007 — clean_dominant_with_rate_in_loser
- **Tell:** Dominant mix-shift on segment A AND a within-segment rate change on segment B. Tests whether tool reports both segments correctly (vs. mix_shift_002 which puts both effects on the same segment).

## Category: honest_non_anomaly (current: 1 / target: 4–6)

### no_anomaly_002 — segment_anomaly_within_aggregate_noise
- **Tell:** Aggregate within ±2σ but ONE segment is 3σ out of band. Tool should report Healthy at aggregate level but optionally surface the segment-level outlier.
- **Failure penalized:** Tools that report "Healthy" and stop, missing segment-level signal worth a flag.

### no_anomaly_003 — pre_known_event_excluded
- **Tell:** Yesterday was a planned promo day in a known-events calendar. Aggregate moved 5σ but the cause is announced; tool should suppress with `pre_known_event` reason.
- **Cost:** Requires calendar input format.

### no_anomaly_004 — weekend_pattern_aggregate
- **Tell:** Baseline includes weekdays only; incident day is a weekend. Aggregate moved 4σ vs weekday-only baseline; correct response is to refuse comparison (baseline doesn't match) and recompute against weekend-only baseline.

### no_anomaly_005 — within_normal_variation_with_visible_lift
- **Tell:** Aggregate moved +2.5σ in the POSITIVE direction. Tests whether tool only suppresses negative moves (a common framing bug).

---

## New categories proposed (not in v0)

### Category: temporal_attribution_trap (~4 cases)
- Cases where the cause window doesn't align with the effect window (e.g., a promo on day T-2 shows up in conversions on day T because checkout lag is 48h).

### Category: cardinality_explosion_trap (~3 cases)
- High-cardinality segmentation produces many low-volume cells; per-cell variance is huge; tool over-fits to single noisy cells.

### Category: cross_metric_consistency_trap (~3 cases)
- Two metrics from the same source disagree on direction (e.g., revenue up but conversion down). Tool should flag rather than pick one.

### Category: schema_evolution_trap (~3 cases)
- Schema changed in the analysis window (new column added, enum value renamed). Per-period segment definitions diverge silently.

---

## Engineering cost summary (rough)

| Bucket | New cases | Total marginal cost |
|---|---|---|
| Cheap parameter rotations (Simpson 4/6/7/8, mix_shift 4/5/6/7, funnel_cancel 4, ungoverned 3, no_anomaly 5, approximate 3) | 13 | ~6 h |
| Schema extensions to existing harness (funnel_cancel 5/7, unsettled 3/6/7/8, ungoverned 5/6/7, no_anomaly 2/4, approximate 2/4/5/6) | 14 | ~3 days |
| Infrastructure work (unsettled 4/5, ungoverned 4, new categories) | 8+ | ~1–2 weeks |

The cheap rotations alone get us from 15 to ~28 cases, comfortably past the 25-case "credibility" threshold without new infra.
