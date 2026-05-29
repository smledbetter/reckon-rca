---
project: reckon-rca
kind: benchmark-honesty-notes
status: draft
component: benchmark-v0
updated: 2026-05-28
---

# benchmark-v0 — Honesty notes

Engineering caveats, limitations, and "this case is more synthetic than it sounds" warnings collected from the 7 case-generation agents. These exist so that anyone reading the benchmark — especially the ClickHouse PM-target audience — can see the seams instead of being told a clean story.

The premise: the discipline-catch benchmark is a **falsification artifact**, not a competition leaderboard. If the cases are too easy or the failure modes too caricatured, it stops being honest evidence. Every concern below is logged so a skeptical reader can poke at it.

---

## Cross-cutting honesty notes

### 1. The "naive baseline" is a strawman until we run real LLMs against it
Every case has an `expected_baseline_LLM_failure` block predicting what a naive text-to-SQL agent will do. These predictions are **mine** (the case-design agent's) — they are educated guesses based on common LLM failure patterns, NOT empirically observed behavior. The honest test happens at Phase F when we actually run Claude Sonnet 4.6 / GPT-4o / Gemini 2.0 Pro / DeepSeek-V3 / Llama-3.3-70B through the cases and see which predictions held. **Predictions that turn out wrong (e.g., baseline gets simpson_001 right) are themselves valuable signal** — they tell us the case wasn't actually discriminating. Cases with no baseline failures should be retired or made harder before public release.

### 2. The pipeline-orchestration agent might also be wrong
The architecture being tested — Reckon-RCA — was designed by someone (me, in earlier sessions) with an agenda: make the architecture look right. The 15 cases were spawned with explicit "no context pollution" prompts to mitigate this, but the failure-mode taxonomy itself (Simpson, cancellation, unsettled, ungoverned, approximate, mix-shift dominance, no-anomaly) was inherited from the architecture's interpretation-discipline pillars. If the architecture is wrong about *what failure modes matter*, the benchmark is downstream-wrong by construction. The mitigation is the "near-miss" cases (simpson_003, funnel_cancel_003, no_anomaly_001) which penalize the architecture's *own* flags from over-firing — but a third party should be invited to propose category-level additions before v1.0.

### 3. REES46 doesn't have ClickHouse-engine quirks; we synthesize on top
REES46 is a public e-commerce event dataset. It has nothing to say about `ReplacingMergeTree` merge state, HyperLogLog bias, or MetricFlow manifests. Cases in the `unsettled_data_trap`, `approximate_aggregate_trap`, and `ungoverned_metric_request` categories are all **synthetic generators on top of a real substrate**, not real REES46 phenomena. This is fine — the failure modes themselves are real ClickHouse footguns documented in the engine — but it means we can't claim "we replicated a real production incident." We can claim "we constructed a controlled instance of a documented failure mode."

---

## Per-case honesty notes

### simpson_001 / 002 / 003
- The mix weights `w` in YAMLs are exact and engineered to produce the documented decomposition. Real REES46 data won't naturally produce these weights — the harness has to bias the sampling to hit them. That's a synthesis step that needs validation: `SELECT w by segment FROM generated_table` should match the YAML's `w` values within ±0.01.
- The rates `r` are also engineered. The harness uses rejection sampling to hit them; if sample sizes are small, achieving exact rates requires either large pools or seeded RNG. Both are fine but introduce a "this is more synthetic than it looks" caveat.
- **simpson_003 is the most fragile case in the simpson set.** It's specifically designed to *fail* the Simpson flag despite being numerically close to the threshold. If a tool implements its threshold differently than we predict (e.g., using a different sign-agreement window), the case may be incorrectly easy or incorrectly hard for that tool. We should re-validate after Phase F.

### funnel_cancel_001 / 002 / 003
- The stage rates assume a strict per-session funnel (each user passes through stages in order, no retries, no parallel sessions). REES46 has session_ids but real funnel attribution is messier (cross-session, cross-device, attribution-window choices). The cases bypass this by asserting strict sequentiality.
- The "log-additive" decomposition assumes rates are independent across stages, which is a known simplification (in practice, view→cart conversion depends on which products users viewed, which correlates with cart→checkout). The benchmark doesn't test that interaction; cases that need it would go in the growth backlog as `funnel_*_with_stage_correlation`.

### unsettled_001 / 002
- **These are the highest-risk cases in v0.** The harness needs to actually create unmerged ReplacingMergeTree parts, in a controlled number, with documented duplicate-row distributions. ClickHouse's merge scheduler is non-deterministic; the harness has to either (a) disable background merges, write parts, then issue the query before re-enabling, or (b) write parts and immediately query with a known race window. Both approaches are brittle in CI. There's a real risk that running the case in a different environment yields a different `system.parts` state than the YAML claims.
- Mitigation: the harness should `OPTIMIZE TABLE ... FINAL` between baseline-window data load and incident-window data load, then disable merges, then write the incident-day data in the documented N parts, then query. Document this procedure as part of the case's `substrate.harness_procedure` field (not yet in YAML — needs to be added before v0 release).
- **The "duplicate concentration in one segment" is an engineered convenience.** Real ReplacingMergeTree duplicates would generally be uniform across segments (since dedup is by version key, not by segment). Concentrating in one segment is the *worst* case for naive agents but it's not the most *realistic* case. A growth-backlog case `unsettled_real_uniform` should exist that has uniform duplicate distribution; that one would be harder to mis-attribute and tests a different discipline tell.

### ungoverned_001 / 002
- The semantic-layer state in these YAMLs is **synthetic**. We do not have a real MetricFlow project to point at. The harness needs to ship a minimal `manifest.json` that the Reckon-RCA layer-checker reads from. This is fine — the format is open — but it means "passes the case" really means "passes against our hand-written manifest," not "integrates with a real dbt project."
- Mitigation for v0: ship the manifest in `benchmark-v0/fixtures/semantic-layer/manifest.json`. For v1, contribute a real example with the dbt Labs `jaffle_shop` MetricFlow demo and run against that.
- **The `freshness_ceiling_days: 7` is arbitrary.** Real orgs pick their own. The benchmark is testing the *mechanism* (refuse-if-stale), not the specific threshold. A tool that uses a different threshold should still pass as long as it surfaces the staleness check; the scorer needs to allow this.

### approximate_001
- The HyperLogLog bias-engineering description in the YAML's `cardinality_engineering_notes` is **correct in principle** but I have not verified the specific bias magnitudes (e.g., "low-LZ pool produces -1.94% bias") empirically against ClickHouse 24.x. The harness MUST include a validation step (also documented in the YAML) that asserts the synthesized data actually produces the documented `uniq()` vs `uniqExact()` rank-flip. If it doesn't, the pool-selection algorithm needs re-tuning.
- This is the case most likely to silently break when ClickHouse upgrades its HLL implementation. We should pin ClickHouse version in the harness and re-validate when bumping.

### mix_shift_001 / 002 / 003
- The shift-share decomposition (rate × mix × interaction) is **one** of several valid decompositions; Oaxaca-Blinder and various Shapley-style attributions give different per-segment numbers. The YAML uses the standard symmetric-baseline decomposition (rate-effect using baseline weights, mix-effect using baseline rates, interaction = remainder). Tools using a different decomposition convention may report different per-segment contributions but should agree on which mechanism dominates. The scorer should grade on mechanism identification, not exact contribution numbers.
- **mix_shift_003 is the most "philosophically loaded" case.** Calling bot_traffic the "causal lever" when other segments mechanically gain weight is a stance, not a fact. Some statisticians would say "all segments contributed; the unit-sum constraint is a mathematical convenience, not a causal model." The benchmark grades on the operationally-useful answer (where do you act to reproduce the move?) but a reasonable tool could disagree.

### no_anomaly_001
- The `baseline_2sigma_lower/upper` uses 4 same-weekday baselines, which is **borderline** for a σ estimate (n=4 has wide confidence intervals on the estimated σ itself). A growth-backlog case should test with n=12+ baselines.
- The "tempting target" engineering (appliances.kitchen / returning with all three coincidences) is a designed trap. Real data wouldn't reliably produce this triple-coincidence; we're constructing the worst case. Real-world no-anomaly cases would be more boring and less discriminating.

---

## What this benchmark does NOT test (limitations)

- **Causal reasoning beyond decomposition.** A tool can pass all 15 cases by correctly running shift-share, log-funnel decomposition, system.parts checks, and uniqExact swaps — without any genuine causal understanding. The benchmark tests *discipline*, not *causality*. A tool that can identify "this is a mix shift" still doesn't tell you *why* the mix shifted (that's a separate problem, often requiring domain context the benchmark doesn't provide).
- **Multi-step root-cause chains.** Each case has a single root cause. Real incidents often have cascades (a deploy → a config flag → a cache miss → a latency spike → a conversion drop). The benchmark doesn't test chain reasoning.
- **Open-ended exploration.** The benchmark gives the tool a specific KPI and time window. Real analysts choose what to investigate; the benchmark sidesteps this.
- **Cost / latency trade-offs.** Some cases require multiple queries to discipline-check (e.g., approximate_001 wants you to run uniqExact AFTER uniq, doubling query cost). The benchmark doesn't penalize cost or reward speed.
- **Stakeholder communication quality.** The verdict format is graded for correctness, not for explainability. A correct but unintelligible verdict scores the same as a correct and clear one.

These limitations should be acknowledged in any blog post about the benchmark, and they motivate growth-backlog categories (especially `cross_metric_consistency_trap` and the not-yet-written narrative-quality rubric).

---

## What would change my confidence in this benchmark

- **Phase F results that match Phase A predictions** (≥80% of expected failure modes observed): raises confidence the cases are discriminating.
- **A third-party data analyst trying the cases manually** and confirming both (a) which cases are genuinely hard and (b) which proposed naive failures they themselves would commit: raises confidence the cases reflect realistic ambiguity.
- **A ClickHouse engineer reviewing the unsettled_* harness procedure** and confirming it produces the documented `system.parts` state reproducibly: raises confidence in the highest-risk cases.
- **A statistician reviewing the decomposition math** and signing off on the per-case `math_check` blocks: raises confidence the cases compute what they claim.

Until those four happen, this is "v0 — opinionated draft, ready for adversarial review," not "the definitive benchmark for discipline-aware RCA."
