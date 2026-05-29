"""Ratio-metric kernel: shift-share decomposition with Simpson's-paradox flag.

For a ratio metric ``R = sum_i(n_i) / sum_i(d_i)`` decomposed across a
single dimension (segments ``i``), this kernel computes the classical
shift-share decomposition of ``ΔR = R_anomaly − R_baseline`` into three
additive components per segment:

- **pure_rate_effect**  ``w_baseline_i × (r_anomaly_i − r_baseline_i)``
  — what would the aggregate have done if mix had stayed fixed at baseline.
- **pure_mix_effect**   ``(w_anomaly_i − w_baseline_i) × r_baseline_i``
  — what would the aggregate have done if rates had stayed fixed at baseline.
- **interaction**       ``(w_anomaly_i − w_baseline_i) × (r_anomaly_i − r_baseline_i)``
  — residual cross-term.

where ``w_i = d_i / sum_j(d_j)`` is segment weight and ``r_i = n_i / d_i`` is
segment rate. ``sum_i(pure_rate + pure_mix + interaction) = ΔR`` exactly
(modulo floating-point rounding).

**Simpson's-paradox flag** fires when the aggregate ``ΔR`` has opposite sign
from the within-segment-weighted rate change (``sum_i w_baseline_i × Δr_i``).
That's the classical detector: *"if mix had stayed flat at baseline, where
would the rates alone have taken us?"* — if the answer is the opposite
direction from where the aggregate actually went, mix shift is the load-
bearing driver and any LLM verdict naming a per-segment rate as the cause
is wrong.

Returns a ``RatioKernelResult`` with the full decomposition plus segments
ranked by ``|total_effect|`` (biggest contributors first), plus a typed
receipt for replay.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from reckon_rca import __version__
from reckon_rca._hashing import stable_hash
from reckon_rca.adapters.base import SubstrateAdapter, TimeWindow
from reckon_rca.kernel.base import Slice
from reckon_rca.receipts.schema import StageReceipt


@dataclass(frozen=True)
class RatioSliceDecomp:
    """Per-segment shift-share decomposition row."""

    slice: Slice
    baseline_numerator: float
    baseline_denominator: float
    anomaly_numerator: float
    anomaly_denominator: float
    baseline_weight: float       # w_b_i = d_b_i / sum_j d_b_j
    anomaly_weight: float        # w_a_i = d_a_i / sum_j d_a_j
    baseline_rate: float         # r_b_i = n_b_i / d_b_i
    anomaly_rate: float          # r_a_i = n_a_i / d_a_i
    pure_rate_effect: float
    pure_mix_effect: float
    interaction_effect: float
    total_effect: float          # = sum of the three above


@dataclass(frozen=True)
class RatioDecomposition:
    """Aggregate decomposition + Simpson flag."""

    aggregate_ratio_baseline: float
    aggregate_ratio_anomaly: float
    total_delta: float                  # R_anomaly − R_baseline
    total_rate_effect: float            # sum over slices
    total_mix_effect: float
    total_interaction: float
    simpsons_paradox_flag: bool


@dataclass(frozen=True)
class RatioKernelResult:
    numerator_metric: str
    denominator_metric: str
    dimension: str
    baseline_window: TimeWindow
    anomaly_window: TimeWindow
    decomposition: RatioDecomposition
    ranked_slices: tuple[RatioSliceDecomp, ...]
    skipped_slices: tuple[str, ...]     # slice keys skipped due to zero denominator
    metric_function_class_numerator: str
    metric_function_class_denominator: str
    receipt: StageReceipt


class RatioKernel:
    """Shift-share kernel for ratio metrics. One dimension at a time.

    Usage:
        kernel = RatioKernel(adapter=warehouse_adapter)
        result = kernel.rank(
            numerator_metric="purchases",
            denominator_metric="sessions",
            dimension="user_segment",
            baseline_window=baseline,
            anomaly_window=anomaly,
        )
        if result.decomposition.simpsons_paradox_flag:
            ...   # any verdict attributing the move to a per-segment rate is wrong

    Multi-dimensional joint shift-share is a v0.3 thing; v0.2 deliberately
    keeps the API one-dimension-at-a-time because that's what the eval
    harness needs to grade an LLM verdict against.
    """

    STAGE_SUBTYPE = "ratio_decomposition"

    def __init__(
        self,
        adapter: SubstrateAdapter,
        package_version: str = __version__,
    ) -> None:
        self.adapter = adapter
        self.package_version = package_version

    def rank(
        self,
        *,
        numerator_metric: str,
        denominator_metric: str,
        dimension: str,
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
        top_k: int = 10,
    ) -> RatioKernelResult:
        if top_k <= 0:
            raise ValueError(f"top_k must be positive, got {top_k}")

        baseline_num = self.adapter.compute_metric(
            metric=numerator_metric, group_by=[dimension], time_window=baseline_window
        )
        baseline_den = self.adapter.compute_metric(
            metric=denominator_metric, group_by=[dimension], time_window=baseline_window
        )
        anomaly_num = self.adapter.compute_metric(
            metric=numerator_metric, group_by=[dimension], time_window=anomaly_window
        )
        anomaly_den = self.adapter.compute_metric(
            metric=denominator_metric, group_by=[dimension], time_window=anomaly_window
        )

        baseline_num_by = {row[0][dimension]: row[1] for row in baseline_num.rows}
        baseline_den_by = {row[0][dimension]: row[1] for row in baseline_den.rows}
        anomaly_num_by = {row[0][dimension]: row[1] for row in anomaly_num.rows}
        anomaly_den_by = {row[0][dimension]: row[1] for row in anomaly_den.rows}

        total_baseline_den = sum(baseline_den_by.values())
        total_anomaly_den = sum(anomaly_den_by.values())
        total_baseline_num = sum(baseline_num_by.values())
        total_anomaly_num = sum(anomaly_num_by.values())

        aggregate_baseline = (
            total_baseline_num / total_baseline_den if total_baseline_den > 0 else 0.0
        )
        aggregate_anomaly = (
            total_anomaly_num / total_anomaly_den if total_anomaly_den > 0 else 0.0
        )

        all_values = sorted(
            set(baseline_num_by) | set(baseline_den_by) | set(anomaly_num_by) | set(anomaly_den_by),
            key=str,
        )

        slice_decomps: list[RatioSliceDecomp] = []
        skipped: list[str] = []
        for value in all_values:
            b_n = baseline_num_by.get(value, 0.0)
            b_d = baseline_den_by.get(value, 0.0)
            a_n = anomaly_num_by.get(value, 0.0)
            a_d = anomaly_den_by.get(value, 0.0)
            if b_d <= 0 and a_d <= 0:
                skipped.append(f"{dimension}={value} (zero denominator in both windows)")
                continue
            b_w = b_d / total_baseline_den if total_baseline_den > 0 else 0.0
            a_w = a_d / total_anomaly_den if total_anomaly_den > 0 else 0.0
            b_r = b_n / b_d if b_d > 0 else 0.0
            a_r = a_n / a_d if a_d > 0 else 0.0
            pure_rate = b_w * (a_r - b_r)
            pure_mix = (a_w - b_w) * b_r
            interaction = (a_w - b_w) * (a_r - b_r)
            total = pure_rate + pure_mix + interaction
            slice_decomps.append(
                RatioSliceDecomp(
                    slice=Slice(cut=((dimension, value),)),
                    baseline_numerator=b_n,
                    baseline_denominator=b_d,
                    anomaly_numerator=a_n,
                    anomaly_denominator=a_d,
                    baseline_weight=b_w,
                    anomaly_weight=a_w,
                    baseline_rate=b_r,
                    anomaly_rate=a_r,
                    pure_rate_effect=pure_rate,
                    pure_mix_effect=pure_mix,
                    interaction_effect=interaction,
                    total_effect=total,
                )
            )

        total_delta = aggregate_anomaly - aggregate_baseline
        total_rate = sum(s.pure_rate_effect for s in slice_decomps)
        total_mix = sum(s.pure_mix_effect for s in slice_decomps)
        total_interaction = sum(s.interaction_effect for s in slice_decomps)

        simpsons = _detect_simpsons(total_delta=total_delta, total_rate_effect=total_rate)

        decomposition = RatioDecomposition(
            aggregate_ratio_baseline=aggregate_baseline,
            aggregate_ratio_anomaly=aggregate_anomaly,
            total_delta=total_delta,
            total_rate_effect=total_rate,
            total_mix_effect=total_mix,
            total_interaction=total_interaction,
            simpsons_paradox_flag=simpsons,
        )

        # Rank by |total_effect|; tie-break by slice cut for determinism.
        ranked = tuple(
            sorted(slice_decomps, key=lambda s: (-abs(s.total_effect), s.slice.cut))
        )[:top_k]

        num_class = _function_class(self.adapter, numerator_metric)
        den_class = _function_class(self.adapter, denominator_metric)

        receipt = self._build_receipt(
            numerator_metric=numerator_metric,
            denominator_metric=denominator_metric,
            dimension=dimension,
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            top_k=top_k,
            decomposition=decomposition,
            ranked=ranked,
            skipped=skipped,
            num_class=num_class,
            den_class=den_class,
        )

        return RatioKernelResult(
            numerator_metric=numerator_metric,
            denominator_metric=denominator_metric,
            dimension=dimension,
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            decomposition=decomposition,
            ranked_slices=ranked,
            skipped_slices=tuple(skipped),
            metric_function_class_numerator=num_class,
            metric_function_class_denominator=den_class,
            receipt=receipt,
        )

    def _build_receipt(
        self,
        *,
        numerator_metric: str,
        denominator_metric: str,
        dimension: str,
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
        top_k: int,
        decomposition: RatioDecomposition,
        ranked: tuple[RatioSliceDecomp, ...],
        skipped: list[str],
        num_class: str,
        den_class: str,
    ) -> StageReceipt:
        inputs = {
            "adapter_version": self.adapter.adapter_version,
            "substrate_kind": self.adapter.substrate_kind,
            "numerator_metric": numerator_metric,
            "denominator_metric": denominator_metric,
            "dimension": dimension,
            "baseline_window": {
                "start": baseline_window.start.isoformat(),
                "end": baseline_window.end.isoformat(),
            },
            "anomaly_window": {
                "start": anomaly_window.start.isoformat(),
                "end": anomaly_window.end.isoformat(),
            },
            "top_k": top_k,
        }
        outputs: list[dict[str, Any]] = [asdict(s) for s in ranked]
        payload = {
            "numerator_metric": numerator_metric,
            "denominator_metric": denominator_metric,
            "dimension": dimension,
            "baseline_window": inputs["baseline_window"],
            "anomaly_window": inputs["anomaly_window"],
            "decomposition": asdict(decomposition),
            "ranked_slices": outputs,
            "skipped_slices": list(skipped),
            "metric_function_class_numerator": num_class,
            "metric_function_class_denominator": den_class,
        }
        return StageReceipt(
            stage="kernel",
            stage_subtype=self.STAGE_SUBTYPE,
            inputs_hash=stable_hash(inputs),
            outputs_hash=stable_hash(outputs),
            payload=payload,
            code_version=self.package_version,
            substrate_adapter_version=self.adapter.adapter_version,
            timestamp=datetime.now(UTC),
        )


def _detect_simpsons(*, total_delta: float, total_rate_effect: float) -> bool:
    """Aggregate moved one way; pure rate effect (baseline-weighted) moved the
    other way. Both must be non-trivially nonzero (avoid noise-only flips).
    """
    eps = 1e-9
    if abs(total_delta) < eps or abs(total_rate_effect) < eps:
        return False
    return math.copysign(1.0, total_delta) != math.copysign(1.0, total_rate_effect)


def _function_class(adapter: SubstrateAdapter, metric_name: str) -> str:
    """Read the function class declared by the adapter for a metric. Default
    'exact' if the adapter doesn't expose the attribute (back-compat with v0.1
    adapters).
    """
    getter = getattr(adapter, "metric_function_class", None)
    if getter is None:
        return "exact"
    try:
        return getter(metric_name)
    except (KeyError, AttributeError, NotImplementedError):
        return "exact"
