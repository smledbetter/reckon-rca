# reckon-rca

> Deterministic dimensional-contribution + shift-share + funnel kernels for warehouse RCA, with typed re-runnable receipts and a pure-function grader for scoring LLM-based RCA tools against deterministic ground truth. Kernel + eval-harness OSS build (0.2.0.dev0).

This is the OSS kernel + eval-harness build of an architecture originally pitched as *"deterministic kernel + bounded LLM specialists + structured falsification + typed receipts for trusted agentic root-cause analysis."* As of 2026-05-29, seven smokes in [`benchmark-v0/`](benchmark-v0/) with pre-committed pass/fail criteria established empirically that Opus 4.7 with tool use already exhibits most of the LLM-touching discipline the specialists/falsification layers were designed to enforce. The architecture as originally framed is substantially falsified. **What's left, and what this repo ships, is the part that still earns its complexity**: deterministic dimensional + shift-share + funnel decomposition with typed replayable receipts, plus a pure-function grader for using the kernel as a quality gate for OTHER LLM-based RCA tools.

The full post-falsification status doc and the skeptical-engineer outreach memo are companion documents kept outside this OSS repo; the seven smoke runs and locked criteria that back the falsification claim live in [`benchmark-v0/`](benchmark-v0/) and are reproducible from this repo alone.

## Status

| Layer | Status | Where |
|---|---|---|
| Substrate adapter (warehouse, DuckDB-backed) | **Built** | `src/reckon_rca/adapters/` |
| Dimensional contribution kernel (PRISM-pattern: contribution × surprise) | **Built** | `src/reckon_rca/kernel/contribution.py` |
| **Ratio kernel** — shift-share decomposition (rate × mix) + Simpson's-paradox flag | **Built (new in 0.2)** | `src/reckon_rca/kernel/ratio.py` |
| **Funnel kernel** — multiplicative log-linear stage decomposition + stage-cancellation flag | **Built (new in 0.2)** | `src/reckon_rca/kernel/funnel.py` |
| Typed receipt schema (Pydantic, frozen, hashable) | **Built** | `src/reckon_rca/receipts/schema.py` |
| Deterministic re-run hashing (`inputs_hash` / `outputs_hash` match) | **Built** | `src/reckon_rca/_hashing.py` |
| **Metric function-class declaration** (`exact` vs `approximate`) — kernels record in receipt | **Built (new in 0.2)** | `MetricDef.function_class` |
| **Eval-harness grader** — `Verdict`, `GroundTruth`, `Grade`, `grade_verdict()` | **Built (new in 0.2)** | `src/reckon_rca/eval/grader.py` |
| NYC Yellow Taxi demo (March 2020 COVID drop) | **Built** | `demos/nyc_taxi/` |
| Tests (45 passing, ruff clean) | **Built** | `tests/` |
| Strict-mode exact-aggregate refusal (kernel raises on `approximate`) | Designed, not built | — |
| Specialists (bounded-LLM 4-label labelers) | Designed, not built | — |
| Aggregator (consensus verdict from specialist labels) | Designed, not built | — |
| Falsification (pre-committed hypothesis tests as runtime pipeline) | Designed, not built — but the *methodology* is what backed all 7 [`benchmark-v0/`](benchmark-v0/) smokes | — |
| `rca` CLI / webhook trigger | Designed, declared in `pyproject.toml`, not built | — |
| ClickHouse-native adapter (DuckDB adapter likely works via CH extension, untested) | Untested | — |

The "designed, not built" LLM-touching layers are exactly the layers whose value-prop the [`benchmark-v0/`](benchmark-v0/) smokes put under empirical pressure. Their absence from this build is intentional pending a reframing pass, not a roadmap commitment.

## Architecture

```
                Incident question + warehouse
                                │
                                ▼
      ┌────────────────────────────────────────────────────────┐
      │ KERNEL — deterministic SQL                             │
      │                                                        │
      │   ✓  Dimensional contribution ranking       [BUILT]    │
      │      (contribution × surprise, Poisson z)              │
      │   ✓  Shift-share (rate × mix) for ratios    [BUILT]    │
      │   ✓  Multiplicative funnel decomposition    [BUILT]    │
      │   ✓  Simpson's-paradox flag                 [BUILT]    │
      │   ✓  Stage-cancellation flag                [BUILT]    │
      └────────────────────────────────────────────────────────┘
                                │
                                ▼
      ┌────────────────────────────────────────────────────────┐
      │ SPECIALISTS — bounded LLMs                  [DESIGNED] │
      │   per candidate: one of                                │
      │   {Origin, Symptom, Healthy, Defer}                    │
      └────────────────────────────────────────────────────────┘
                                │
                                ▼
      ┌────────────────────────────────────────────────────────┐
      │ AGGREGATOR — deterministic consensus        [DESIGNED] │
      │   labels × calibrated reliability weights              │
      └────────────────────────────────────────────────────────┘
                                │
                                ▼
      ┌────────────────────────────────────────────────────────┐
      │ FALSIFICATION — pre-committed hypothesis    [DESIGNED] │
      │   tests; failure → verdict downgraded                  │
      └────────────────────────────────────────────────────────┘
                                │
                                ▼
      ┌────────────────────────────────────────────────────────┐
      │ RECEIPT                                                │
      │   ✓  StageReceipt (Pydantic, frozen, hashable)         │
      │      emitted by adapter + 3 kernels + grader [BUILT]   │
      │   ✓  metric_function_class declared          [BUILT]   │
      │      (exact | approximate)                             │
      │   ◌  per-stage receipt chain through full   [designed] │
      │      pipeline (specialists / falsification)            │
      └────────────────────────────────────────────────────────┘
                                ▲
                                │
                                │  alternative entry point — bypass the
                                │  un-built specialist / falsification
                                │  layers and use the kernel as a grader:
                                │
      ┌────────────────────────────────────────────────────────┐
      │ EVAL HARNESS — grade ANY RCA tool's verdict [BUILT]    │
      │   grade_verdict(verdict, ground_truth) → Grade         │
      │   cause_identified / direction_correct /               │
      │   magnitude_within_tolerance / abstention_correct /    │
      │   disciplines_present / overall_pass + StageReceipt    │
      └────────────────────────────────────────────────────────┘
```

The eval harness is the **lower-right entry point** in the diagram: skip the unbuilt LLM layers entirely, use the kernel as a quality gate against ANY RCA tool's structured verdict. This is the surviving-segment use case (after the falsification documented in [`benchmark-v0/`](benchmark-v0/)) made concrete.

## What the three kernels do

**`ContributionKernel`** (simple KPIs). For each declared dimension, ranks slices by `contribution × surprise`. Contribution = `anomaly_value − baseline_value × scale`. Surprise = Poisson z-magnitude. Coverage reported per candidate but doesn't enter the ranking. PRISM-pattern (rank-based) — citation in `kernel/contribution.py:1-21`.

**`RatioKernel`** (ratio KPIs). For a ratio `R = Σnᵢ / Σdᵢ` across segments, computes the additive shift-share decomposition:
- `pure_rate_effect` — what would ΔR have been if mix stayed at baseline
- `pure_mix_effect` — what would ΔR have been if rates stayed at baseline
- `interaction` — residual cross-term

Identity: `Σ(pure_rate + pure_mix + interaction) = ΔR` exactly. **Simpson's-paradox flag** fires when aggregate ΔR has opposite sign from the baseline-weighted pure-rate effect — i.e., *"if mix had stayed flat, where would rates have taken us?"* answers the opposite direction from where the aggregate actually moved.

**`FunnelKernel`** (funnel-product KPIs). For stages `s₁ × s₂ × … × sₙ`, computes the log-linear additive identity `Δlog F = Σ Δlog sᵢ` exactly. **Stage-cancellation flag** fires when `Σ|Δlog sᵢ|` is much larger than `|Δlog F|` — i.e., per-stage motion mostly cancelled in the aggregate. A naive "funnel is healthy" verdict would miss real per-stage action.

All three emit `StageReceipt`s with `inputs_hash`, `outputs_hash`, `code_version`, `substrate_adapter_version`, and (for ratio + funnel) the `metric_function_class` for every metric they touched (`exact` or `approximate` — declarative, recorded honestly).

## What the eval harness does

A pure function from structured verdict + structured ground truth to structured grade:

```python
from reckon_rca.eval import grade_verdict, Verdict, GroundTruth, Direction, KpiShape
from reckon_rca.kernel import Slice

grade = grade_verdict(
    verdict=Verdict(
        top_cause=Slice.of(user_segment="new_mobile_users"),
        direction=Direction.UP,
        magnitude_pct=1.80,
        abstained=False,
        flagged_disciplines=frozenset(),  # naive verdict applied no discipline
    ),
    ground_truth=GroundTruth(
        kpi_shape=KpiShape.SIMPLE,
        true_cause=None,
        true_direction=Direction.CANNOT_DETERMINE,
        true_magnitude_pct=None,
        should_abstain=True,    # this is the unsettled_001 shape: no real anomaly
        required_disciplines=frozenset({"used_FINAL_or_systemparts_or_uniqExact"}),
    ),
)

# Grade is a frozen dataclass with the structured outcome + a replay receipt:
#   grade.abstention_correct          → False  (should have abstained)
#   grade.cause_identified            → False
#   grade.direction_correct           → False
#   grade.magnitude_within_tolerance  → False
#   grade.disciplines_present         → False
#   grade.overall_pass                → False
#   grade.notes                       → ("Ground truth required abstention…",
#                                         "Missing required disciplines: [...]")
#   grade.receipt                     → StageReceipt(stage="verdict",
#                                                     stage_subtype="eval_grade", ...)
```

Bring your own parser: free-form LLM prose has to be reduced to a `Verdict` before grading. The deterministic grade is what's load-bearing; deterministic prose-to-`Verdict` parsing is a build-it-yourself problem (or use an LLM extractor — that part is convention, not pipeline).

## Quick start

```bash
# Requires Python 3.13+ (uses datetime.UTC and 3.13-only typing features).
# uv is the recommended installer because the build backend is uv_build;
# plain pip can resolve uv_build from PyPI but is less tested.

uv venv --python python3.13
uv pip install -e ".[dev,demo]"

# Verify the build (~13s)
.venv/bin/pytest -q
# → 45 passed in ~13s

# Run the NYC Yellow Taxi demo (downloads ~45MB of TLC parquet on first run)
.venv/bin/python -m demos.nyc_taxi.scenarios gate1
# → [gate1] PASS — Manhattan dominance + airport signal both in top-3
```

## Repository layout

```
src/reckon_rca/
  adapters/
    base.py       # SubstrateAdapter, MetricResult, NodeRecord, ...
    warehouse.py  # DuckDB-backed warehouse implementation
                  #   + MetricDef.function_class ('exact' | 'approximate')
                  #   + WarehouseAdapter.metric_function_class()
  kernel/
    base.py       # CandidateRanking, KernelResult, Slice
    contribution.py  # ContributionKernel.rank(...)
    ratio.py      # RatioKernel + RatioDecomposition + Simpson flag
    funnel.py     # FunnelKernel + FunnelDecomposition + cancellation flag
  eval/
    grader.py     # Verdict, GroundTruth, Grade, grade_verdict(...)
  receipts/
    schema.py     # StageReceipt, DiscoveryReceipt (Pydantic, frozen)
  _hashing.py     # stable_hash() — deterministic Python-object hash
tests/
  conftest.py
  test_contribution_kernel.py   # 8 tests
  test_warehouse_adapter.py     # 8 tests
  test_ratio_kernel.py          # 6 tests (new in 0.2)
  test_funnel_kernel.py         # 6 tests (new in 0.2)
  test_grader.py                # 17 tests (new in 0.2)
demos/nyc_taxi/
  setup.py        # Download + ingest TLC trip data
  spec.py         # Metric + dimension declarations
  scenarios.py    # Gate 1 scenario (CLI entrypoint)
```

Python 3.13. Dependencies: `duckdb>=1.4.0`, `pydantic>=2.9.0`. Optional `anthropic` (unused in current build — kept declared so the future specialists layer can import it without an extras change), `pyarrow`/`httpx` (for the demo).

## What this is NOT useful for today

Front-loaded because you'll find this out anyway:

- **Not a complete RCA tool.** Kernel + grader. No LLM specialists, no consensus aggregator, no falsification, no verdict-shipping pipeline.
- **Not ClickHouse-native.** The adapter is DuckDB-backed. ClickHouse compatibility likely works through DuckDB's CH extension but is untested. ([`benchmark-v0/`](benchmark-v0/) talks directly to `clickhouse-local`; the substrate of *that* harness is bespoke Python, not this package.)
- **Not a drop-in replacement for `Opus + run_sql`.** The [`benchmark-v0/`](benchmark-v0/) smokes show Opus 4.7 spontaneously exhibits most of the discipline the unimplemented layers were designed to enforce. If you want production RCA quality today on warehouse data, give Opus tool-use access to your warehouse and a thoughtful prompt; it will pass the seven smokes in this benchmark for ~$0.50-$5/case.
- **Not a verdict prose parser.** Eval-harness `grade_verdict()` takes a structured `Verdict`. You convert free-form LLM prose to `Verdict` yourself (or via your own LLM extractor) — that part is convention, not pipeline.

## What this IS useful for

- **Grading an LLM-based RCA tool against deterministic ground truth.** Hand the kernel an incident with known truth; ask the LLM-tool the same question; convert its verdict to a `Verdict`; `grade_verdict()` returns a structured pass/fail per dimension (cause, direction, magnitude, abstention, disciplines) + a replay receipt. Same shape as the `benchmark-v0/` locked-criteria smokes, runnable inside your test suite. **Worked example:** [`benchmark-v0/eval-harness-validation/`](benchmark-v0/eval-harness-validation/) re-grades the real Opus / Sonnet / GPT-4o prose verdicts from `unsettled_001` and `approximate_001` against pre-committed `GroundTruth`s and gets 5/5 grades consistent with the manual `FINDINGS.md` scoring — confirms the harness's five dimensions reproduce the locked-criteria methodology on real verdicts.
- **Catching Simpson's paradox and stage-cancellation in your kernel's own ground truth.** The ratio kernel's Simpson flag and the funnel kernel's stage-cancellation flag give you machine-readable signals that a `simple`-shape grade would miss — useful both for the grader (you know the LLM verdict needs to flag these too) and as a sanity check on the kernel's own confidence.
- **Reading the kernels as concrete code.** Contribution kernel ~200 lines, ratio kernel ~270 lines, funnel kernel ~200 lines, all type-hinted, all tested. If you want to see what *"deterministic warehouse-RCA discipline with receipts"* looks like as actual Python rather than as architecture-doc boxes, this is it.
- **Replay-determinism as a primitive.** `_hashing.py` + `StageReceipt.outputs_hash` is the bit-deterministic-replay primitive that survives intact post-falsification; you can adopt this pattern in any deterministic stage you wire into your own pipeline.

## Influences

- **PRISM** ([arXiv:2601.21359](https://arxiv.org/abs/2601.21359)) — anomaly score decomposition into internal + external, rank-based combination. Contribution × surprise composition in `kernel/contribution.py` is a PRISM-pattern adaptation for warehouse substrate (no caller/callee axis). Cited in-source.
- **Shift-share / mix-shift decomposition** — standard econometrics technique for decomposing aggregate change into within-group rate change and between-group composition change. Used here for ratio metrics.
- **Log-linear funnel decomposition** — `Δlog F = Σ Δlog sᵢ` is the multiplicative analog of additive shift-share; standard product-analytics technique.
- **ORTHRUS** and **InvarLLM** — referenced in the adapter contract (`adapters/base.py`) as the kernel-class rule table for non-warehouse substrates. Not implemented here.

## License

MIT — see [LICENSE](LICENSE).

## Repo layout

- [`src/reckon_rca/`](src/reckon_rca/) — the kernel + grader + receipts package
- [`tests/`](tests/) — 45 unit tests covering all three kernels + the grader
- [`demos/nyc_taxi/`](demos/nyc_taxi/) — Gate 1 scenario against the March 2020 NYC TLC trip drop
- [`benchmark-v0/`](benchmark-v0/) — the seven falsification smokes (Simpson, HLL bias, ungoverned-metric refusal, no-anomaly suppression, production-realistic, stripe-realistic, unsettled-data ReplacingMergeTree) + the v0.2 grader end-to-end validation. **The substrate the falsification was run on; primary artifact for any external review of the methodology.**

## Changelog

### 0.2.0.dev0 (2026-05-29)

Post-falsification narrow-scope build, focused on the eval-harness use case:

- **`RatioKernel`** — shift-share decomposition (`pure_rate`, `pure_mix`, `interaction`) + Simpson's-paradox flag. Identity test: components sum to total ΔR within `1e-9`.
- **`FunnelKernel`** — multiplicative log-linear stage decomposition + stage-cancellation flag. Identity test: `Σ Δlog sᵢ = Δlog F` within `1e-9`.
- **`eval.grade_verdict()`** — pure-function grader. `Verdict + GroundTruth → Grade` with per-dimension bools (cause, direction, magnitude, abstention, disciplines) + a replayable `StageReceipt`. Includes `unsettled_001`-shape tests demonstrating the grader correctly distinguishes the naive-failure verdict from the disciplined-Opus verdict.
- **`MetricDef.function_class`** — every metric now declares `"exact"` or `"approximate"`. Ratio + funnel kernels record this in their receipts. Forcing-function value: the kernel can't quietly use an approximate aggregate without it being declared.
- 29 new unit tests (45 total, all passing; ruff clean).
- **End-to-end validation against real benchmark-v0 verdicts**: [`benchmark-v0/eval-harness-validation/`](benchmark-v0/eval-harness-validation/) hand-parses the actual Opus / Sonnet / GPT-4o prose verdicts from two smokes (`unsettled_001` + `approximate_001`) into structured `Verdict`s, calls `grade_verdict()`, and compares against the manual `FINDINGS.md` scoring. **5/5 grades consistent.** Confirms the five-dimension grade reproduces the locked-criteria methodology on real verdicts; surfaces the multi-cause limitation honestly (`stripe_realistic_001` would need a `top_causes: list[Slice]` extension that's not in v0.2).

### 0.1.0.dev0

- Initial OSS build. Contribution kernel + warehouse adapter + receipt schema + NYC Taxi demo + 16 tests.
