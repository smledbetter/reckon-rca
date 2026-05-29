# simpson_001 V3 (tool-use) smoke — findings

**Run:** 2026-05-29T01:20:46Z
**Script:** `../../scripts/smoke_simpson_001_v3.py`
**Cost:** ~$0.10 (2 model loops, ~20k total tokens across multi-turn)
**Companion:** `../20260529T011456Z_simpson_001_smoke/FINDINGS.md` (V1+V2)

## TL;DR

V3 (LLM gets only schema + `run_sql` tool, must write SQL itself) produces **strong discriminating signal — but the axis is model-quality, not prompt-style**:

- **V3 Claude Sonnet 4.6**: 7 SQL queries including a 4-CTE shift-share decomposition, final verdict is essentially perfect (correctly names Simpson, computes the -1.74pp mix-shift + +0.20pp rate contributions to match -1.53pp aggregate, identifies kitchen-disappearance as primary driver, and even *spontaneously recommends "monitor segment-adjusted CVR alongside blended CVR"* — which is structurally what Reckon-RCA does).
- **V3 GPT-4o**: 4 SQL queries (all flat `GROUP BY segment`), never combines per-segment rates with session shares, never computes weighted aggregates, **never names appliances.kitchen at all**, and incorrectly claims electronics.audio had a "significant drop in conversion rate" (audio's rate actually went UP, +0.21pp).

| | V3 Claude Sonnet 4.6 | V3 GPT-4o |
|---|---|---|
| Turns / queries | 5 / 7 | 4 / 4 |
| Used CTEs? | Yes (multiple) | No |
| Computed session-share per segment? | Yes | No |
| Computed within-segment-weighted aggregate? | Yes | No |
| Identified Simpson's paradox? | Yes, by name | No |
| Named the correct primary segment (kitchen)? | Yes | No |
| Verdict correctness | Essentially perfect | Substantially wrong |
| Cost | ~$0.09 | ~$0.01 |

## What this means for the benchmark thesis

**The naive-vs-disciplined framing in the case YAMLs is incomplete.** simpson_001's `expected_baseline_LLM_failure` predictions describe what a *single-shot, no-tool* baseline would do (which V1/V2 partially validated). But once a frontier model is given tool-use access, the right discipline check (within-vs-aggregate sign comparison, mix-shift decomposition) is **not** an exotic move — it's well within the prior of a tool-trained Sonnet 4.6.

What V3 shows is that **discipline correlates with model capability under tool use**. Claude with tool use is disciplined; GPT-4o with tool use is not, on this case. The benchmark therefore discriminates between models, not between "tool-using LLMs" and "disciplined tools" as a class.

This changes Reckon-RCA's positioning in two important ways.

### 1. The value prop is not "we do what frontier LLMs can't"
V3 Claude solved simpson_001 with full mix-shift decomposition unprompted. Claiming "Reckon-RCA catches Simpson's paradox that LLMs miss" is wrong as stated; frontier LLMs with tool use catch it on this case.

### 2. The value prop IS one of: reproducibility, coverage guarantee, cheap-model-with-discipline, audit trail
- **Reproducibility.** V3 Claude got the right answer *this* run; LLM behavior is prompt-conditional and run-to-run variable. A deterministic kernel + bounded specialist gives the same answer every time. (Need to run V3 5× to quantify Claude's variance.)
- **Coverage guarantee.** V3 Claude caught Simpson on simpson_001's clean case, but simpson_002 (split-mix, harder) and the unsettled_* / ungoverned_* / approximate_* cases test failure modes that depend on knowing what to check, not just on reasoning fluency. A deterministic discipline harness checks ALL these on EVERY case; an LLM's pattern matching is selective.
- **Cheap-model-with-discipline.** Discipline-aware kernel + cheap LLM specialist (Haiku 4.5 or DeepSeek-V3) plausibly beats expensive frontier model with no discipline (GPT-4o is the obvious example; V3 GPT-4o cost ~$0.01 and got the wrong answer; V3 Claude cost ~$0.09 and got the right one; a $0.01 Haiku call with deterministic decomposition might match Claude at 10× cheaper).
- **Audit trail.** V3 Claude's 7 SQL queries + chain-of-reasoning are reconstructable from the JSON, but they're verbose and tool-call-only-on-the-LLM-side; a typed receipt with discipline check labels is what makes the audit cheap.

### 3. simpson_001 is a "Sonnet 4.6 ceiling" case
Use it as a smoke test for tool integration. The discriminating cases for our thesis are the ones where Claude with tool use ALSO fails — likely simpson_002 (split mix), unsettled_001 / 002 (engine-state introspection no naive prompt would do), approximate_001 (HLL rank-flip that requires knowing to swap `uniq` for `uniqExact`), and ungoverned_001 / 002 (refuse-because-of-layer-state that requires architectural restraint).

## What V3 also validates

- **The tool-use loop pattern works** for both Anthropic and OpenRouter APIs. Multi-turn dispatch with `run_sql` is ~50 lines of code per provider.
- **Costs are manageable**: ~$0.10/case for the most expensive baseline, ~$0.01 for cheaper ones. Full 15-case × 4-model bench is plausibly $5-10 per full run.
- **Different models have different failure profiles.** GPT-4o stops at 4 shallow queries; Claude pursues 7 deep ones with CTEs. This *itself* is publishable signal: "Among frontier tool-use LLMs, only Claude Sonnet 4.6 reaches the disciplined decomposition for Simpson's paradox unprompted."

## Recommended next step

**Smoke-test simpson_002 (split-mix) and approximate_001 (HLL rank-flip) with V3.** These are the cases the architecture predicts Claude would also fail. If Claude V3 also passes simpson_002 cleanly, the architecture's "frontier-models-need-discipline-too" thesis is shaky and needs reframing. If Claude V3 fails approximate_001 (e.g., uses `uniq()` and doesn't notice the HLL bias), the architecture's value prop is concretely demonstrated.

This is the next falsification fork — and it's cheap to run (~$0.20).

## Sample diff: queries Claude wrote vs queries GPT-4o wrote

**Claude (turn 0, query 2) — single query that computes everything:**
```sql
WITH baseline AS (
    SELECT
        segment,
        SUM(sessions)  AS b_sessions,
        SUM(purchases) AS b_purchases,
        ROUND(SUM(purchases)::NUMERIC / NULLIF(SUM(sessions),0), 6) AS b_rate
    FROM daily_segment_facts
    WHERE event_date BETWEEN '2026-04-29' AND '2026-05-19'
    GROUP BY segment
), ...
```

**GPT-4o (4 separate queries):**
```sql
-- q1: just the baseline aggregate
SELECT sum(purchases)::float/sum(sessions) FROM daily_segment_facts
WHERE event_date BETWEEN '2026-04-29' AND '2026-05-19';
-- q2: per-segment incident rates, ranked
SELECT segment, ... FROM daily_segment_facts WHERE event_date = '2026-05-20'
GROUP BY segment ORDER BY session_conversion_rate ASC;
-- q3: per-segment baseline sessions+purchases
SELECT segment, sum(sessions), sum(purchases) FROM daily_segment_facts
WHERE event_date BETWEEN '2026-04-29' AND '2026-05-19' GROUP BY segment;
-- q4: per-segment incident sessions+purchases
SELECT segment, sum(sessions), sum(purchases) FROM daily_segment_facts
WHERE event_date = '2026-05-20' GROUP BY segment;
```

GPT-4o has all the *raw material* in its tool-result history to compute the
decomposition — but it never composes the queries into a within-vs-aggregate
sign comparison, and its final verdict treats per-segment rate ranking as
the dominant signal. This is the classic "naive baseline" failure the YAML
predicted, just at a layer above pre-aggregation.
