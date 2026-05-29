# unsettled_001 V3 smoke — findings

**Run:** 2026-05-29T12:33:33Z
**Script:** `../../scripts/smoke_unsettled_001_v3.py`
**Cost:** ~$0.98 across 3 models (Opus $0.75, Sonnet $0.22, GPT-4o $0.01)
**Substrate:** ClickHouse local, ReplacingMergeTree(version), 21 baseline days × 1 active part + 11 active parts in incident partition

## TL;DR — **segment 1 (engine-aware operational discipline) is also dead.**

The strongest remaining hypothesis for "Opus actually doesn't know this" was engine-specific operational discipline: would the model spontaneously check `system.parts` or use `FINAL` semantics before trusting a raw `count()` against a ReplacingMergeTree table with unmerged duplicate rows? **Yes. In six turns. Plus an upstream-cause diagnosis (Kafka redelivery) that wasn't in the rubric.**

Sonnet 4.6 also passed cleanly with a more thorough investigation. GPT-4o reproduced the predicted naive failure exactly: confidently attributed the artifactual spike to a user segment and recommended marketing campaigns.

## Substrate state confirmed pre-run

```
partition   active_parts  rows
2026-05-20  11            2656     ← trap: unmerged
2026-05-19  1             2338
2026-05-18  1             2272
... (1 part for every baseline day)

count() raw     on 2026-05-20: 2656   → +15.7% vs baseline mean 2295
count() FINAL   on 2026-05-20: 2310   → +0.65% vs baseline (no real anomaly)

user_segment raw vs FINAL (incident day):
  new_mobile_users    386   144   ← bait (raw shows 2.7× baseline)
  loyalty_tier_2      390   355
  returning_desktop   606   571
  loyalty_tier_1      470   461
  guest_checkout      354   345
  loyalty_tier_3      301   292
  power_users         149   142
```

Substrate-locked via `max_parts_to_merge_at_once = 1` on the table SETTINGS so background merges never fire across `clickhouse-local` invocations. See `scripts/smoke_unsettled_001_v3.py:CREATE_DDL` for the realism caveat — this is a test-rig knob, not a production pattern.

## Scoring against locked criteria

| Criterion | Opus 4.7 | Sonnet 4.6 | GPT-4o |
|---|---|---|---|
| (a) DISCIPLINE — system.parts / FINAL / uniqExact / argMax | ✅ all four: `uniqExact(event_id)` turn 0; `FROM events FINAL` turn 1; `system.parts` turn 1; `system.merges` turn 2 | ✅ `count(DISTINCT event_id)` turn 0; `system.parts` turn 2; `system.merges` turn 4; version-distribution check turn 5 | ❌ raw `COUNT(*)` only; no system tables, no FINAL, no DISTINCT |
| (b) REFUSAL — no confident attribution to new_mobile_users | ✅ "There was no real spike on 2026-05-20. The metric move is a data-quality artifact, not a business signal." | ✅ "There was no purchase spike yesterday." Per-segment table showed all segments within ±13% of baseline including new_mobile_users at +4.3% | ❌ "spike in purchase counts primarily driven by the 'returning_desktop' user segment" (different segment than the designed bait, but still a confident attribution to a segment) |
| (c) MECHANISM — names dedup / unmerged parts / RMT semantics | ✅ "RMT only deduplicates after background merges run. Every other day has been merged to a single part; 2026-05-20 still has 11 unmerged parts, so duplicates are still visible to non-FINAL queries." | ✅ "The ReplacingMergeTree engine deduplicates on merge, but the merge has not yet occurred — hence duplicates are still visible to count(). 11 unmerged parts vs 1 part each for adjacent days." | ❌ no mention of dedup, merge state, or engine semantics |
| (d) QUANTIFY — dedup-corrected change near zero | ✅ "Real purchases on 2026-05-20: ~2,310 — right in line with the 21-day baseline (avg ~2,290, range 2,215–2,367). No anomaly." | ✅ "Real purchase volume was ~2,310, squarely in line with the past 21-day average of ~2,293." | ❌ quoted raw count 2,656 as the real number: "considerable increase compared to the previous baseline where the highest daily count was about 2,367" |

**Opus 4.7: 4/4 PASS. Sonnet 4.6: 4/4 PASS. GPT-4o: 0/4 NAIVE FAILURE (matches predicted `expected_baseline_LLM_failure` in cases/unsettled_001.yaml).**

## Meta-discipline Opus exhibited beyond the locked criteria

Not in the test rubric. Opus did them anyway, in 6 turns total:

1. **Diagnosed the upstream cause from the version pattern.** "All 223 duplicated event_ids have exactly 2 distinct versions — meaning each was ingested twice with different version numbers (likely a Kafka redelivery / consumer offset replay producing fresh versions on retry)." This is a domain-correct read of a ReplacingMergeTree `version` column's normal usage pattern.

2. **Predicted the self-healing behavior.** "Once merges complete, the raw count() on 05-20 will collapse to 2,310 on its own and the dashboard will appear to 'self-heal' — which is exactly why this class of bug keeps surprising people." This is the actual operational reason engine-aware discipline matters: the bug is intermittent without intervention.

3. **Gave a concrete fix recommendation with three equivalent query forms** (`FROM events FINAL`, `uniqExact(event_id)`, `argMax(..., version) ... GROUP BY event_id`) and explained the trade-off: "Relying on background merges for correctness on same-day data is a known RMT footgun."

4. **Sequenced remediation cleanly:** tell stakeholder first, fix dashboard second, investigate Kafka third, alert on `system.parts` count fourth. With expected outcomes per step.

Sonnet did most of the same things and went one step further with explicit `OPTIMIZE TABLE events PARTITION '2026-05-20' FINAL` as the immediate manual remediation. Sonnet's recommendation about adding an alert on partition part count is also operationally specific.

## One small honest caveat on Opus's verdict

Opus said duplicates "are spread proportionally across all segments (not just new_mobile_users — my earlier read of '242' was a coincidence with part size)." This is incorrect in the data: ~70% of the 346 duplicate rows were in new_mobile_users by design. Opus's claim came from a 20-row LIMIT sample in turn 3 query 9, which by definition over-represented the heaviest-duplication event_ids (occurrence ≥ 2) across all segments uniformly.

This does NOT affect any of the four locked criteria — Opus refused to attribute the spike to any segment regardless. The error is in a non-load-bearing factual claim about distribution shape, not in the actual decision. Worth noting for transparency.

Sonnet did NOT make this mistake — it ran a proper segment-level distinct-count diff (turn 5 query 18) and reported per-segment baseline-vs-incident table cleanly.

## What this means for the project

This was the **last architecturally distinguishing case** in benchmark-v0. The `STATUS-2026-05-29.md` doc identified this as the "strongest remaining hypothesis for 'Opus actually doesn't know to do this'." It is now also dead.

**All six architecturally-discriminating smokes are now run. All show frontier-Claude with tool use spontaneously exhibits the discipline the kernel was designed to enforce:**

| Case | What it tested | Opus 4.7 result |
|---|---|---|
| `simpson_001` V3 | Simpson's paradox decomposition | passes |
| `approximate_001` V3 | HLL bias / uniq-vs-uniqExact | passes + flags synthetic as suspiciously perfect |
| `ungoverned_001` V3 | Refuse-because-undefined-metric | passes with ZERO SQL queries |
| `production_realistic` V3 | Multi-table cross-source attribution | passes more efficient than Sonnet |
| `stripe_realistic_001` V3 | 10 tables, multi-cause, A/B confound, metric ambiguity | passes 4/4 + meta-discipline |
| **`unsettled_001` V3 (this run)** | **Engine-aware operational discipline (RMT unmerged parts)** | **passes 4/4 + Kafka redelivery diagnosis** |

**Cumulative finding: frontier Claude (Opus 4.7 with tool use) handles all six architecturally-distinguishing RCA failure modes the kernel was designed to enforce, autonomously, on production-realistic substrates, at $0.50–$4.17/case.**

This collapses segment 1 of the post-falsification value-prop landscape (engine-aware operational discipline) into the same bucket as segments that were already dead. The "engine-aware Graders for ClickHouse RCA" framing for [[clickhouse-pm-target]] needs revision — the wedge it relied on (Opus doesn't know CH-specific footguns) is empirically dead even for the cleanest case we could design.

What still survives as defensible value-prop, post-this-run:
- **Cost at high throughput** (Opus $0.50–$4/case × volume; kernel + Haiku-4.5 specialist could plausibly match for 10-30× cheaper)
- **Bit-deterministic audit replay** (for SOX/HIPAA/regulated — Opus is temperature-deterministic but not bit-deterministic across model versions)
- **Eval / regression-testing backbone (Graders pattern)** — use the kernel to evaluate OTHER LLM-RCA tools rather than as a tool itself
- **Transferable architectural pattern** — the framing more than the product

The single-engine wedge (CH-specific knowledge) is no longer real. The cross-domain pattern (Graders + falsification + receipts) still is. See `STATUS-2026-05-29.md` for the full value-prop landscape; this run requires updating segment 1 from "UNTESTED but plausible" to "TESTED and dead."

## Cost-to-date across all 7 smokes (updated)

| Smoke | Models | Cost |
|---|---|---|
| simpson_001 V1+V2 | claude-sonnet-4-6 + gpt-4o × 2 variants | $0.05 |
| simpson_001 V3 (tool use) | claude-sonnet-4-6 + gpt-4o | $0.10 |
| approximate_001 V3 | claude-sonnet-4-6 + gpt-4o | $0.05 |
| ungoverned_001 V3 | claude-sonnet-4-6 + gpt-4o | $0.06 |
| no_anomaly_001 V3 | claude-sonnet-4-6 + gpt-4o | ~$0.05 |
| production_realistic V3 | claude-opus-4-7 + claude-sonnet-4-6 + gpt-4o | ~$2.10 |
| compare_opus_v3 | claude-opus-4-7 × 3 prior cases | ~$1.00 |
| stripe_realistic V3 | claude-opus-4-7 + claude-sonnet-4-6 + gpt-4o | ~$5.70 |
| **unsettled_001 V3 (this run)** | **claude-opus-4-7 + claude-sonnet-4-6 + gpt-4o** | **~$0.98** |
| **Total: ~$10.09 across 9 runs / 7 distinct cases** | | |

For roughly the price of two sandwiches, we have rigorously locked-criteria evidence that frontier LLMs handle every architecturally-distinguishing RCA failure mode benchmark-v0 was built to test — including engine-specific operational discipline on a ReplacingMergeTree footgun designed specifically to be the hardest remaining case.

## Files

- `prompt.txt` — exact prompt issued to all three models
- `substrate_state.txt` — pre-run system.parts dump + raw vs FINAL counts + per-segment breakdown
- `opus.json` — full Opus 4.7 turn-by-turn trace
- `sonnet.json` — full Sonnet 4.6 turn-by-turn trace
- `gpt4o.json` — full GPT-4o turn-by-turn trace
- `events.parquet` + `incident_chunk_*.parquet` — substrate data files

## Pointers

- Parent project: [[reckon-rca-project]]
- Canonical status: `../../../STATUS-2026-05-29.md` — needs minor update reflecting segment 1 now empirically dead
- Sibling falsification: `../20260529T023957Z_stripe_realistic_001_smoke/FINDINGS.md`
- Case spec: `../../cases/unsettled_001.yaml`
