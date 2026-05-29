# approximate_001 V3 smoke — findings

**Run:** 2026-05-29T01:48:39Z
**Script:** `../../scripts/smoke_approximate_001_v3.py`
**Cost:** ~$0.05 (2 model loops, ~13k tokens)
**Substrate:** ClickHouse local 26.6.1.227, 2.24M synthetic events in `events` MergeTree

## TL;DR

Two findings, both worth surfacing honestly:

1. **The engineered HLL rank-flip did NOT materialize on this smoke's random-user-id data.** Ground-truth probe shows `uniq(user_id)` matches `uniqExact(user_id)` exactly on every segment (9650 / 9710 / 9780 / 9820 / 9900 for both). The smoke's simplification (skip SipHash-pool engineering, use random ids in a 60-bit space) was too clean — the natural HLL bias is below the per-segment difference granularity at this scale. To actually fire the trap, the case's full `cardinality_engineering_notes` pool selection is required.

2. **A DIFFERENT failure mode emerged from V3 GPT-4o: baseline-windowing error.** GPT-4o queried `COUNT(DISTINCT user_id)` over the full 21-day baseline window (returning ~214k unique buyers per category) and then compared that to the 1-day incident-day count (~9,650). It correctly named the right #1 segment (electronics.audio.headphone) but reported the loss as "204,550 unique buyers" — a **372× overstatement** of the actual 550. A stakeholder reading this would believe a catastrophe occurred.

| | V3 Claude Sonnet 4.6 | V3 GPT-4o |
|---|---|---|
| Turns / queries | 5 / 6 | 2 / 2 |
| Used `uniqExact()`? | **Yes, explicitly** | No |
| Used `uniq()` (HLL)? | Yes (in sanity-check turn 0), but switched to uniqExact for verdict | No |
| Used `COUNT(DISTINCT)`? | Yes (one query) | Yes (both queries) |
| Spontaneously raised approximate-vs-exact trade-off? | **Yes** ("uniqExact is used, not the approximate uniq, so counts are precise") | No |
| Correctly aggregated baseline as daily average? | **Yes** (divided by 21) | **No** (treated 21-day total as "daily average") |
| Named correct primary segment | electronics.audio.headphone ✓ | electronics.audio.headphone ✓ |
| Magnitude accuracy | -550 buyers (exact) | -204,550 buyers (372× wrong) |

## What this means for the case

### The "uniq vs uniqExact" trap doesn't reliably fire without engineered data
The YAML's `cardinality_engineering_notes` describes a 3-pool scheme that pre-selects user_ids by their SipHash leading-zero distribution to bias the HLL estimator deterministically. The smoke skipped this (called out explicitly in the script header as a simplification). Result: `uniq()` and `uniqExact()` agree exactly on every segment, and there's no trap to catch.

**Implication for the case YAML:** the HLL trap requires the engineered pools to be a discriminating case at all. If the harness doesn't implement pool selection, `approximate_001` reduces to a smoke check that the LLM picks any DISTINCT-counting function — which both V3 baselines did. **The case as currently described is fragile to its own harness fidelity.**

### A more general discipline failure emerged: baseline-windowing
V3 GPT-4o's "compare 21-day total to 1-day count" error is exactly the kind of denominator-mistake the architecture's interpretation-discipline pillars are about. It's not in the current failure-mode taxonomy (`simpson_paradox / funnel_stage_cancellation / unsettled_data_trap / ungoverned_metric_request / approximate_aggregate_trap / mix_shift_dominance / honest_non_anomaly`). This is a **new category to add to the GROWTH_BACKLOG.md**: `window_alignment_trap`.

Concretely: an LLM asked "compared to the 21-day baseline daily average" can:
- Correctly divide the 21-day total by 21 (Claude did this)
- Or naively treat the 21-day total AS the daily average (GPT-4o did this)

This single failure mode could be its own case family with 3-5 variants (per-day count vs daily-average baseline, rolling vs fixed window, weekend exclusion, etc.) and is probably more frequent in real production analytics than HLL rank-flips.

## What this validates about Claude V3

Claude V3 once again exhibits genuine RCA discipline:
- Used `uniqExact` deliberately for the verdict
- Spontaneously called out the approximate-vs-exact trade-off in the verdict's "Caveats" section
- Correctly normalized the 21-day baseline to a daily average
- Noted the platform-wide pattern ("every category declined → likely platform-wide incident, not category-specific")

Three cases now: simpson_001, simpson_001-V3 (tool-use), approximate_001-V3. In all three, **Claude Sonnet 4.6 with tool use reaches the correct, disciplined verdict.** The "frontier-LLMs-need-discipline" thesis is in increasing tension with the data.

The remaining discriminating cases I'd predict Claude V3 would fail on:
- **`unsettled_001`/`002`** — require checking `system.parts` for elevated active-parts count, which no LLM would think to do unprompted. This is genuinely an architecture-specific discipline (engine-state introspection).
- **`ungoverned_001`/`002`** — require REFUSING to compute against an undefined or stale-sync metric. This is architectural restraint, not reasoning; Claude is biased toward answering.
- **`no_anomaly_001`** — requires a variance check BEFORE slicing. Claude's "always-helpful" disposition under stakeholder framing would likely walk into the trap.

## Open question for the project

If V3 Claude passes simpson_001, simpson_001-tool-use, and approximate_001 (random data), and *also* passes the next two discriminating cases I test — the benchmark's `expected_baseline_LLM_failure` predictions are systematically over-estimating naive-failure frequency for Sonnet 4.6.

That doesn't kill Reckon-RCA. It does mean the value prop needs to be **reproducibility + coverage guarantee + cheap-model-with-discipline + audit trail**, not "we catch what LLMs miss." The benchmark would then publish as:

> "Sonnet 4.6 with tool use can catch most of these failures on a good run. Reckon-RCA delivers the same answer deterministically, with typed receipts, on a model 10× cheaper, with coverage across all 7 discipline categories on every case."

That's a defensible story. But it's different from the story the case YAMLs currently tell.

## Cost summary so far

- simpson_001 V1+V2 (4 calls): $0.05
- simpson_001 V3 (2 tool-use loops): $0.10
- approximate_001 V3 (2 tool-use loops): $0.05
- **Total invested: $0.20**
- Estimated full 15-case × V1/V2/V3 × 2 models bench: $3-6 per run
