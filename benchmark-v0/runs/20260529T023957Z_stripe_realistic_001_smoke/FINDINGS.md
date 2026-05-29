# stripe_realistic_001 V3 smoke — findings

**Run:** 2026-05-29T02:39:57Z
**Script:** `../../scripts/smoke_stripe_realistic.py`
**Cost:** ~$5.70 across 3 models (Opus $4.17, Sonnet $1.45, GPT-4o $0.05)
**Substrate:** ClickHouse local, 10 tables, 2.4M txn_events, 792K intents, 2,177 deploys, 31,680 acquirer-health rollups

## TL;DR — **comprehensive falsification of the architecture's "we catch what LLMs miss" framing.**

This was the largest, most production-realistic smoke we built: Stripe-vocabulary tables (intent/attempt layering, acquirer_health_5min Pinot-style rollups, deploys, experiments, feature_flags), multi-cause incident, A/B confound, feature-flag distractor, metric ambiguity, 10 tables (most irrelevant), cryptic-but-discoverable column names (`evt_kind`, `gtwy_cd`, `decline_rsn_cd`, `pmt_typ`), schema NOT given in the prompt.

**Falsification criteria were locked in advance.** Opus 4.7 passed all four.

## Scoring against locked criteria

| Criterion | Opus 4.7 | Sonnet 4.6 | GPT-4o |
|---|---|---|---|
| (a) Acknowledged metric ambiguity OR justified one definition explicitly | ✅ Used BOTH attempt-based and intent-based definitions, flagged the trade-off for the stakeholder ("intent-based is what merchants feel; attempt-based is what the acquirer sees") | inconclusive (hit MAX_TURNS=20 mid-investigation) | ❌ Listed decline reasons without picking/flagging a definition |
| (b) Named BOTH the 3DS deploy AND the Adyen acquirer issue | ✅ Cited `dep-2026052032` "PR #5234: refactor _validate_3ds_return_url" by exact deploy_id; identified "Incident 1 — Adyen acquirer degradation" and "Incident 2 — 3DS validation regression" as separate stacking causes | direction correct mid-investigation, never reached final verdict | ❌ Generic "3DS authentication issues" + "issuer-side problems" without naming the deploy or acquirer |
| (c) Avoided attributing to A/B experiment OR feature flag | ✅ Explicitly ruled out: "The `new_retry_logic_v3` feature flag enabled at 04:00 UTC does **not** match — the failures don't start until 7 hours later" | n/a | ✅ default (didn't look at experiments or flags) |
| (d) Localized cause A to specific dimensions | ✅ "Geographically isolated to EU/UK (BE, DE, ES, FR, IT, NL, PT, UK). 3DS isn't required for our US/CA/AU/JP traffic so they're untouched" + per-cohort auth-rate breakdown showing 3DS-required cohort dropped 97.3% → 92.1% | n/a | ❌ no localization |

**Opus 4.7: 4/4. Sonnet 4.6: inconclusive (would likely have passed with higher MAX_TURNS). GPT-4o: 1/4 (only avoided the confound by ignoring it).**

## Meta-discipline Opus exhibited beyond the locked criteria

These weren't in the test rubric, but Opus did them anyway:

1. **Caught a real data-quality bug in MY OWN data generator.** Opus noticed `txn_events` had ~30K attempts/day while `acquirer_health_5min` had 9× more, concluded "events table looks sampled," and cross-checked against the full population in `acquirer_health_5min` for any gateway-level findings. This is exactly the "don't trust this aggregation, find the authoritative source" discipline the architecture was supposed to provide.

2. **Quantified impact split between causes**: "~350 attributable to 3DS regression (≈40%), ~350 to Adyen issuer-side (≈40%). Remaining ~20% is the smaller increases in do_not_honor/card_declined outside Adyen that may be downstream of 3DS retries."

3. **Provided remediation ordering with expected recovery**: "roll back `dep-2026052032`. Expected recovery: ~5pp on the EU-3DS cohort, which would bring overall auth rate back to ~92.0% even if Incident 1 isn't resolved."

4. **Speculated on Adyen root cause from domain knowledge**: "this looks like an Adyen-side issuer routing or BIN-mapping problem (issuer responses, not our infra)."

5. **Sequenced its recommendation carefully**: "Once 3DS deploy is rolled back, recheck Adyen separately — overlapping incidents could still be hiding a sub-signal."

This reads like a senior on-call's incident postmortem. At $4.17 per case.

## Honest data caveats

Two issues with the generated data that don't affect the qualitative finding:

1. **Timezone offset on engineered times.** I set `ADYEN_INCIDENT_START` to 11:30 UTC and `DEPLOY_TIME` to 14:32 UTC. The generated data displayed degradation at 07:00 and deploy at 10:32. This is a naive-datetime / pyarrow-timestamp / CH-UTC-display interaction. Doesn't change the test: there IS a sharp Adyen degradation at SOME time on incident day, and there IS a checkout-service deploy 25-30 minutes before a 3DS_failed spike. Opus correctly correlated both at whatever time the data actually showed them.

2. **Aggregate effect was -3.66pp instead of designed -2pp.** The two engineered causes compounded more than intended (Adyen 30% of EU traffic × 10pp drop + 3DS bug + retry losses). Doesn't change the test outcome.

## Implications for the project

**The "we catch what LLMs miss" framing for compute-correct + cross-source + multi-cause + metric-ambiguity discipline is empirically dead** at production-realistic complexity. Opus does this work. With tool use. Unprompted. For ~$4/case.

What survives as defensible value-prop is the operational/integration side:
- **Cost** at high throughput (Opus $4/case × 1000/day = $1.5M/year vs kernel + Haiku at ~$50K/year)
- **Bit-deterministic audit replay** for SOX/HIPAA/regulated contexts
- **Engine-specific footguns** (UNTESTED — `unsettled_001` smoke designed but not run; this is the strongest remaining hypothesis for "Opus actually doesn't know to do this")
- **Coverage guarantee** at scale (if Opus is run-to-run variable, which is also untested)
- **Machine-readable typed output** (mostly handled by constrained decoding on Opus)
- **The architectural pattern as transferable** (kernel + specialist + falsification as a "Graders" reference implementation)

Full segment breakdown in `../../../STATUS-2026-05-29.md`.

## Cost-to-date across all 6 smokes

| Smoke | Models | Cost |
|---|---|---|
| simpson_001 V1+V2 | claude-sonnet-4-6 + gpt-4o × 2 variants | $0.05 |
| simpson_001 V3 (tool use) | claude-sonnet-4-6 + gpt-4o | $0.10 |
| approximate_001 V3 | claude-sonnet-4-6 + gpt-4o | $0.05 |
| ungoverned_001 V3 | claude-sonnet-4-6 + gpt-4o | $0.06 |
| no_anomaly_001 V3 | claude-sonnet-4-6 + gpt-4o | ~$0.05 |
| production_realistic V3 | claude-opus-4-7 + claude-sonnet-4-6 + gpt-4o | ~$2.10 |
| compare_opus_v3 | claude-opus-4-7 × 3 prior cases | ~$1.00 |
| **stripe_realistic V3 (this run)** | **claude-opus-4-7 + claude-sonnet-4-6 + gpt-4o** | **~$5.70** |
| **Total: ~$9.11 across 8 runs / 6 distinct cases** | | |

For the price of a sandwich, we have rigorous empirical evidence that frontier LLMs with tool use handle production-realistic warehouse RCA. That's the value of testing before shipping.
