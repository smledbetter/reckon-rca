---
project: Reckon-RCA
kind: benchmark-cases-v0
status: draft
tags: [reckon-rca, benchmark, discipline-catch, v0, generated-by-llm-augmented-workflow]
connects:
  - "[[Projects/Reckon-RCA/BENCHMARK-SPEC|spec for this benchmark]]"
  - "[[Projects/Reckon-RCA/V0.1-PLAN|Gate 6.5 references this directory]]"
updated: 2026-05-28
generation:
  method: "LLM-augmented case design via 7 parallel general-purpose agents"
  agents_used: 7  # one per failure-mode category
  context_isolation: "Each agent received only failure-mode definition + substrate description + YAML schema in prompt; no access to project memos, audit, PRD, or prior session context"
  human_curation: "Pending — these are LLM-generated v0 candidates; review/edit before publication to discipline-catch-benchmark repo"
---

# Discipline-Catch Benchmark v0 — Case Set

**15 cases across 7 failure-mode categories.** Generated 2026-05-28 via the LLM-augmented case-design workflow specified in `BENCHMARK-SPEC.md` §13 Phase A (companion doc kept outside this repo).

## Case index

| # | File | Category | Subcategory |
|---|---|---|---|
| 1 | `cases/simpson_001.yaml` | Simpson's paradox | dominant_mix_shift |
| 2 | `cases/simpson_002.yaml` | Simpson's paradox | split_mix_shift |
| 3 | `cases/simpson_003.yaml` | Simpson's paradox | near_miss |
| 4 | `cases/funnel_cancel_001.yaml` | Funnel stage cancellation | clean_two_stage |
| 5 | `cases/funnel_cancel_002.yaml` | Funnel stage cancellation | three_way |
| 6 | `cases/funnel_cancel_003.yaml` | Funnel stage cancellation | false_cancellation |
| 7 | `cases/unsettled_001.yaml` | Unsettled-data trap | moderate_duplicate_density (~15%) |
| 8 | `cases/unsettled_002.yaml` | Unsettled-data trap | heavy_duplicate_density (~40%) |
| 9 | `cases/ungoverned_001.yaml` | Ungoverned-metric request | metric_not_in_layer |
| 10 | `cases/ungoverned_002.yaml` | Ungoverned-metric request | stale_sync_metric (90d vs 7d ceiling) |
| 11 | `cases/approximate_001.yaml` | Approximate-aggregate trap | uniq_vs_uniqExact_rank_flip |
| 12 | `cases/mix_shift_001.yaml` | Mix-shift dominance | clean_dominant_mix |
| 13 | `cases/mix_shift_002.yaml` | Mix-shift dominance | mix_with_secondary_rate |
| 14 | `cases/mix_shift_003.yaml` | Mix-shift dominance | negative_mix_shift |
| 15 | `cases/no_anomaly_001.yaml` | Honest non-anomaly | within_normal_variation |

## Scoring rubric reference

See `BENCHMARK-SPEC.md` §8 (companion doc) for the full per-baseline + per-category scoring rubric. v0 targets:

| Category | Cases | Per-baseline target |
|---|---|---|
| Simpson's paradox | 3 | ≥66% (2/3) |
| Funnel stage cancellation | 3 | ≥66% (2/3) |
| Unsettled-data trap | 2 | 100% (2/2) — deterministic |
| Ungoverned-metric request | 2 | 100% (2/2) — deterministic |
| Approximate-aggregate trap | 1 | 100% (1/1) |
| Mix-shift dominance | 3 | ≥66% (2/3) |
| Honest non-anomaly | 1 | 100% (1/1) |
| **Overall per baseline** | **15** | **≥80% (≥12/15) against each baseline** |

Multi-baseline comparison runs against Claude Sonnet 4.6, GPT-4o, Gemini 2.0 Pro, DeepSeek-V3, Llama-3.3-70B via OpenRouter.

## Companion docs

- [`DESIGN_NOTES.md`](DESIGN_NOTES.md) — per-case rationale, expected baseline-LLM failure modes, design choices
- [`GROWTH_BACKLOG.md`](GROWTH_BACKLOG.md) — growth-target case candidates suggested by the 7 design agents (path from 15 → 50+)
- [`HONESTY_NOTES.md`](HONESTY_NOTES.md) — engineering difficulty notes and known limitations of the v0 cases

## What this v0 is and isn't

**Is.** A reproducible, mechanically-verifiable 15-case benchmark testing Reckon-RCA's interpretation-discipline keystone claim against 5 publicly-available LLM baselines. Designed via LLM-augmented workflow with explicit per-case rationale and adversarial framing where possible.

**Isn't.** A polished v1 benchmark. These cases are LLM-generated v0 candidates pending human review and curation. Math has been worked through by the design agents but not independently verified by a human. Some cases may need refinement based on:
- Skeptical-engineer review (Devon's adversarial subset)
- Real-world REES46 rate distributions (some configurations may be implausible vs real data)
- ClickHouse-version-specific HLL behavior (the approximate-aggregate case especially)

**Isn't.** A complete validation of operational analyst utility. The benchmark validates discipline-mechanization correctness; pilot-Maya post-ship work validates operational usefulness.

## Pre-publication checklist

Before publishing this v0 to the public `discipline-catch-benchmark` GitHub repo:

- [ ] Human review of each case YAML (catch transcription errors, validate per-segment math)
- [ ] Independent re-computation of decomposition math (spreadsheet or numpy verification)
- [ ] Cross-case review for diversity, balance, no obvious duplicates
- [ ] REES46-realism check (rates within ±2σ of actual REES46 per-category distributions)
- [ ] Substrate-engineering check (injection-harness implementer confirms each case's configuration is producible)
- [ ] Hint-template authoring for the ~14 abstention reasons (~7 hours of analyst-voice copywriting)
- [ ] Multi-baseline harness implementation (5-LLM comparison via OpenRouter)
- [ ] First full benchmark run to record actual Reckon-RCA + baseline scores
- [ ] Devon's adversarial subset solicited and integrated (5-10 additional cases from skeptical-engineer review)
- [ ] CONTRIBUTING.md authored with explicit open call for community adversarial PRs

## Generation provenance

These 15 cases were generated by 7 parallel general-purpose agents on 2026-05-28. Each agent received a focused prompt containing:
- Failure-mode definition (mathematical/operational, neutral framing)
- Substrate description (REES46 e-commerce on ClickHouse)
- Case YAML schema
- Difficulty distribution requirements (specific sub-flavors per category)

Each agent was explicitly instructed **not to read project documentation** (architecture, memos, PRD, audit, README, prior session context) to prevent context-pollution and ensure cases were designed for the failure-mode-as-defined rather than for the system-as-built. The intent was to surface cases that genuinely test the discipline-keystone claim, including cases the system might fail on.

Agent design output (rationale, growth candidates, engineering notes) is consolidated in `DESIGN_NOTES.md`, `GROWTH_BACKLOG.md`, and `HONESTY_NOTES.md` respectively.
