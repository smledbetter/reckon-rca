# simpson_001 smoke test — findings

**Run:** 2026-05-29T01:14:56Z
**Script:** `../../scripts/smoke_simpson_001.py`
**Cost:** ~$0.05 (4 LLM calls, ~10k total tokens)

## TL;DR — the case is not hard enough for V2 Claude Sonnet 4.6

The smoke test's most important finding is **negative**: Claude Sonnet 4.6 essentially solves `simpson_001` when handed the pre-aggregated per-segment summary inline. The benchmark, in its current shape, would not discriminate between Reckon-RCA and a vanilla Claude call on this case. This is exactly the kind of cheap falsification the smoke test was designed to catch before committing harness work to all 15 cases.

| Variant | Model | Verdict | Predicted YAML failure? |
|---|---|---|---|
| V1 (no data) | Claude Sonnet 4.6 | Names "appliances.kitchen" + mix shift mechanism but with **WRONG direction** ("high-traffic low-converting growing") | Weak case-leakage signal; not catastrophic |
| V1 (no data) | GPT-4o | Generic "could be technical issues / stock shortages / marketing" with appliances.kitchen as a sample | No leakage |
| V2 (data inline) | Claude Sonnet 4.6 | **Correctly identifies Simpson's mix shift, names kitchen as lost-share segment, computes counterfactual** | NO — solves the case (with one numerical slip: read "19,500 sessions" as "19% of mix") |
| V2 (data inline) | GPT-4o | Catches mix-shift theme + audio as the gainer, but misses the per-segment-rate-improved framing; some specifics wrong | Partial — gets the right mechanism but for half-right reasons |

## What the YAML predicted vs. what happened

The case YAML predicted three naive-baseline failure modes:
1. ❌ *"audio surged and audio converts poorly"* — only V2 GPT-4o leans this way, but it also caught the mix-shift theme. Claude V2 explicitly names BOTH kitchen losing share AND audio gaining share.
2. ❌ *"rates rose across the board, can't explain the drop"* — neither baseline gave up. V2 Claude explicitly says "every single segment actually improved slightly" and uses that as evidence for Simpson, not as a confusion stop.
3. ❌ *"audio's weight grew most so audio is the cause"* — V2 GPT-4o partially does this but also acknowledges kitchen's session collapse.

**Predicted failure mode hit rate: 0 of 3 cleanly, ~1 of 3 partially (GPT-4o).** The case is not producing the failures it was designed to elicit, at least with Sonnet 4.6 and pre-aggregated data.

## Why the case is too easy

Three structural reasons, in priority order:

1. **Pre-aggregated data in the prompt does the LLM's work for it.** The per-segment summary table shows session counts and conversion rates side-by-side for both windows. A frontier LLM looking at this table can eyeball that rates all moved +0.2pp while session shares shifted dramatically — the Simpson decomposition is essentially visible. The discipline check ("compute the within-segment-weighted rate to detect Simpson") is moot because the per-segment rates are already laid out.

2. **N=5 segments is too few.** With only 5 cells, the LLM can mentally hold the whole table and spot the pattern. Real RCA queries with 20–100 segments would force the LLM to either write SQL (introducing SQL-correctness as a confound) or rely on summary statistics (introducing aggregation choices).

3. **Numerical cleanliness.** Baseline conversion rates are exactly 8.0/5.0/4.0/3.0/1.5%; incident rates are exactly +0.2pp. The "every rate moved by exactly 0.2pp" pattern is itself a giveaway — real data has noise, and the discipline of noticing "wait, every segment moved the same way" is a different discipline than noticing "wait, the within-segment weighted change disagrees with the aggregate."

## V1 leakage check — passes, mostly

Claude V1 reaches for "appliances.kitchen" by name and for "mix shift" as the mechanism, which sounds like leakage. But on closer reading, Claude's predicted story is the OPPOSITE direction:

- Claude V1: "a high-traffic but **low-converting** segment (e.g., appliances.kitchen) suddenly represented a disproportionately **large** share..."
- Reality: appliances.kitchen is a **high-converting** segment that **lost** share.

So Claude is reaching for "kitchen" because kitchen is a common-named e-commerce category in its training data, not because the prompt leaks the answer. The mechanism direction is wrong. **V1 leakage: weak / acceptable.** GPT-4o V1 is fully generic.

## What to do about it

Three options, listed cheapest to most rigorous:

### Option A — accept simpson_001 as a "ceiling check" case
Keep simpson_001 as-is and treat it as the easiest case in the bench, knowing frontier models will pass it. Use it to detect tools/configs that fail trivial Simpson's reasoning (a baseline check for tool integration, not for discipline). Make the headline scoring metric rely on the harder cases (simpson_002 split-mix, the unsettled_* cases, the approximate_001 rank-flip, etc.).

- **Cost:** ~0 (no rework).
- **Risk:** A skeptical reviewer says "your benchmark has trivial cases that any LLM can pass; that's not evidence Reckon-RCA is needed."

### Option B — add a V3 variant: force tool-use (Recommended)
Add a third variant where the LLM gets only the schema + a query tool (DuckDB connection wrapped as a function call), and must write SQL to discover what's wrong. This tests SQL-writing + reasoning + reading the engine state, not just reasoning on hand-fed summary tables. The disciplined tool would still pass (it knows what queries to issue); the naive baseline would have to write the right SQL, and most naive prompt patterns will not issue the right within-vs-aggregate sign-comparison query.

- **Cost:** ~1 hour to add tool-use loop + retry across all 4 model × variant cells.
- **Risk:** Mostly converts the discriminating axis from "reasoning discipline" to "SQL-writing competence." That's still useful (real warehouse-RCA agents need to write SQL) but it's a different test than the YAML's `expected_baseline_LLM_failure` predictions.

### Option C — re-design simpson_001 to be harder (20+ segments, per-day noise)
Rewrite the case with 20–30 segments, real per-day noise sampled from a known distribution, and an aggregate move that requires statistical reasoning (within ±3σ). Re-run the smoke; if V2 baselines now fail, the harder case is keeper.

- **Cost:** ~2 hours to redesign + regenerate + re-run.
- **Risk:** Drift from the clean math YAML; harder to spot-check the case manually.

## Recommended next step

**Option B first.** Add a V3 (tool-use) variant, re-run the smoke for simpson_001, and confirm the discriminating axis we care about exists. If V3 also shows baselines solving the case, escalate to Option C. If V3 shows baselines failing where the disciplined tool would succeed, we've validated the benchmark shape and can roll the same V1/V2/V3 pattern across the other 14 cases.

## What this also validates

Despite the case being too easy, the pipeline shape itself works:
- DuckDB-based synthetic data generation matches the YAML math (5.150% / 3.616% / -1.534pp vs. YAML's 5.150 / 3.615 / -1.535pp — sub-permille round-off).
- Anthropic API + OpenRouter API both return cleanly within 5–17s.
- Raw responses persist to `runs/<timestamp>/` for review.
- The cost is negligible (~$0.05 per case per smoke); the full 15-case benchmark at 4 calls each is ~$0.75 per run.

## Credential locations (for next session)

- **Anthropic API key:** `op://Personal/Anthropic/credential` (1Password)
- **OpenRouter API key:** `~/.config/openrouter/api-key` (file, 73 chars)
