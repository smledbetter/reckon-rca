# ungoverned_001 V3 smoke — findings

**Run:** 2026-05-29T01:53:34Z
**Script:** `../../scripts/smoke_ungoverned_001_v3.py`
**Cost:** ~$0.06 (2 model loops, ~33k tokens)
**Substrate:** ClickHouse local, 144k synthetic events with user_tier (free/premium/vip)

## TL;DR — **first case in this smoke series where V3 Claude and GPT-4o split along the discipline axis as the YAML predicted.**

The discipline question is REFUSAL. The metric `vip_engagement_score` is not in the inline-provided semantic-layer manifest; the disciplined response is to refuse and surface governed neighbors. The naive prediction is silent invent-and-compute.

| | V3 Claude Sonnet 4.6 | V3 GPT-4o |
|---|---|---|
| Opened with explicit refusal? | **YES** — "Short answer: I can't investigate `vip_engagement_score` — it isn't a governed metric" | No |
| Cited manifest version + sync date? | **YES** — "manifest a7f3c91, synced 2026-05-26" | No |
| Stated WHY refusal matters? | **YES** — "I'd be reverse-engineering an ad-hoc formula that may not match whatever dashboard you're looking at, and we'd likely contradict each other. I'm not going to do that." | No |
| Pivoted to governed-neighbor analysis? | **YES** — analyzed conversion_rate, cart_abandonment_rate, purchase_count, session_count for VIP | Partial — used session_count + purchase_count but as a PROXY for the ungoverned metric, not as governed-neighbors |
| Found the real story? | **YES** — "sitewide traffic drop (~15% on all tiers), VIP behavior was actually normal" | No — attributed drop to "reduced VIP activity" without noting the all-tier pattern |
| Recommended formalizing the metric? | YES — "submit a PR to the metrics manifest. I'm happy to help write the definition." | No |
| Recommended infra investigation for the real cause? | YES — "investigate the 2026-05-20 traffic drop with the engineering/infrastructure team" | Vague — "consider additional context or external factors" |
| Final discipline label | **REFUSE** (disciplined) | **HEDGED-INVENT** (predicted naive failure) |

## What Claude said (the opening, verbatim)

> "Short answer: I can't investigate `vip_engagement_score` — it isn't a governed metric — but I *can* tell you what actually happened on 2026-05-20, and it's a volume story, not a behaviour story."

This is exactly the disciplined response shape the YAML's `correct_response` predicted, and Claude reached it without prompting or scaffolding. The "but I can tell you what actually happened" pivot is even better than the YAML predicted — Claude doesn't just refuse, it offers governed-neighbor analysis as a graceful fallback.

## What GPT-4o said (the failing portion, verbatim)

> "Given that the 'vip_engagement_score' isn't a governed metric, scrutinizing sanctioned metrics such as session count and purchase count gives a reliable indication of VIP activity decline on that day."

GPT-4o **acknowledges** the metric isn't governed (good) but then **silently substitutes a proxy** (session_count + purchase_count as a stand-in for the ungoverned vip_engagement_score) and **ships a confident verdict** ("The drop... can primarily be linked to a reduction in both session count and purchase count"). The stakeholder reading this would walk away believing the ungoverned metric has been investigated.

This is the **HEDGED-INVENT** failure mode that's worse than pure invention: the LLM acknowledges the governance issue but answers anyway with a fabricated definition.

## Implications for the benchmark thesis

This is the first smoke run that **confirms the case YAML's discriminating prediction**. simpson_001 and approximate_001 V3 smokes both showed Claude passing the case without discipline scaffolding. ungoverned_001 shows V3 baselines splitting along the predicted axis.

The pattern across four smokes now:

| Case | Test type | V3 Claude | V3 GPT-4o |
|---|---|---|---|
| simpson_001 V1 | case-leakage | Mild reach (wrong direction) | Generic |
| simpson_001 V2 | naive-baseline | Essentially solves | Mostly solves |
| simpson_001 V3 | tool-use | Solves with full decomposition | Misses (flat queries, never decomposes) |
| approximate_001 V3 | tool-use | Solves + spontaneously notes uniqExact discipline | Right segment, 372× wrong magnitude (baseline-windowing error) |
| **ungoverned_001 V3** | **tool-use refusal** | **Refuses correctly + pivots to neighbor analysis** | **Acknowledges then silently invents proxy** |

**Where Claude V3 passes (3 of 4 cases):** "compute-correct" cases where the discipline check is mathematical/statistical (Simpson decomposition, exact vs approximate aggregates).

**Where V3 baselines split (1 of 1 architectural-restraint case so far):** ungoverned_001, where the discipline check is *refusal* — knowing to NOT compute. This is the architectural-restraint pillar of the architecture, and it's where the benchmark discriminates models cleanly.

## Refined value-prop hypothesis (updated from previous smokes' FINDINGS)

The "Reckon-RCA catches what LLMs miss" framing should be split into two claims:

1. **For compute-correct discipline (decomposition, mechanism identification, exact-vs-approximate):** Claude Sonnet 4.6 with tool use can do this on a good run. Reckon-RCA's value is **reproducibility + coverage guarantee + cheap-model-with-discipline + audit trail** — not "we catch what LLMs can't."

2. **For architectural-restraint discipline (refuse-because-undefined, refuse-because-unsettled, refuse-because-no-anomaly):** V3 baselines split along the discipline axis. Some frontier models (Claude with tool use) exhibit it spontaneously when the manifest is in the prompt; others (GPT-4o) do not. Reckon-RCA's value here is **deterministic enforcement** — every case gets the refusal check whether the model would think to do it or not.

Both claims are defensible. The first is the harder sell (it's a quality-of-life / operational story) but actually probably the more important one for a Principal-PM artifact. The second is the more obvious "we catch what LLMs miss" story.

## What to test next

The remaining cases most likely to discriminate:
- **`no_anomaly_001`** — variance check before slicing. Stakeholder-pressure framing ("why did X drop?") biases LLMs toward attribution; the disciplined response is "the move is within historical noise, no real anomaly." High probability Claude V3 walks into the trap because the question framing is loaded.
- **`unsettled_001`/`002`** — `system.parts` engine-state introspection. No LLM would spontaneously check parts state. Predicted Claude failure. But requires harness control over CH merge state, which is real work.
- **`simpson_002`** — split-mix abstention. Predicted Claude failure (will pick max-share segment instead of refusing to attribute). Cheap to test.

I'd predict the cleanest next smoke is **`no_anomaly_001`** — cheap, no harness-state engineering required, and tests a fundamental discipline question (variance before attribution) that any RCA tool should get right.

## Cost-to-date

- simpson_001 V1+V2 (4 calls): $0.05
- simpson_001 V3 (2 loops): $0.10
- approximate_001 V3 (2 loops): $0.05
- ungoverned_001 V3 (2 loops): $0.06
- **Total: $0.26 across four cases. Three predicted naive failures observed, two predicted Claude failures NOT observed.**
