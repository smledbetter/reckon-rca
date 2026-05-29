"""Funnel-product kernel: multiplicative log-linear stage decomposition.

For a funnel-product metric ``F = s_1 × s_2 × … × s_n`` (e.g., overall
conversion = view→cart × cart→checkout × checkout→purchase), this kernel
computes the additive log-decomposition:

    Δlog F  =  Σ_i Δlog s_i

This is the multiplicative analog of shift-share: each stage's log-rate
change contributes additively to the log-aggregate change. **Exact identity,
not an approximation.**

The kernel takes a sequence of stage-volume metrics ``[m_0, m_1, …, m_n]``
where consecutive pairs form the stage rates ``s_i = m_{i+1} / m_i``. The
overall funnel rate is ``m_n / m_0``.

**Stage-cancellation flag** fires when the aggregate ``|Δlog F|`` is much
smaller than the sum of per-stage ``|Δlog s_i|`` — i.e., stages moved
sharply in opposite directions and cancelled in the aggregate. A naive
"funnel is healthy" verdict would miss real per-stage action.

Returns a ``FunnelKernelResult`` with per-stage decomposition + the
cancellation flag + a typed receipt for replay.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from reckon_rca import __version__
from reckon_rca._hashing import stable_hash
from reckon_rca.adapters.base import SubstrateAdapter, TimeWindow
from reckon_rca.receipts.schema import StageReceipt


@dataclass(frozen=True)
class FunnelStageDecomp:
    """Per-stage decomposition row."""

    stage_index: int
    from_metric: str
    to_metric: str
    baseline_from_volume: float
    baseline_to_volume: float
    anomaly_from_volume: float
    anomaly_to_volume: float
    baseline_rate: float            # to / from
    anomaly_rate: float
    delta_log_rate: float           # log(anomaly_rate) − log(baseline_rate)


@dataclass(frozen=True)
class FunnelDecomposition:
    """Aggregate funnel + stage-cancellation flag."""

    baseline_funnel_rate: float     # last / first
    anomaly_funnel_rate: float
    delta_log_funnel: float
    sum_abs_stage_delta_log: float
    cancellation_ratio: float       # (sum_abs - |delta_log_funnel|) / sum_abs
    stage_cancellation_flag: bool


@dataclass(frozen=True)
class FunnelKernelResult:
    stage_metrics: tuple[str, ...]
    baseline_window: TimeWindow
    anomaly_window: TimeWindow
    stages: tuple[FunnelStageDecomp, ...]
    decomposition: FunnelDecomposition
    metric_function_classes: dict[str, str]
    receipt: StageReceipt


class FunnelKernel:
    """Multiplicative funnel decomposition. Aggregate-only in v0.2.

    Per-dimension funnel decomposition (per-segment funnel attribution within
    each stage) is a v0.3 thing. v0.2 ships aggregate decomposition only
    because that's what's needed to answer *"is the overall funnel rate
    move real, or is it cancelling stages?"* — the eval-harness use case.
    """

    STAGE_SUBTYPE = "funnel_decomposition"

    # If aggregate magnitude is below this floor of stage magnitudes,
    # stage cancellation is significant.
    CANCELLATION_THRESHOLD = 0.5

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
        stage_metrics: list[str],
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
    ) -> FunnelKernelResult:
        if len(stage_metrics) < 2:
            raise ValueError(
                f"funnel needs at least 2 stage metrics, got {len(stage_metrics)}"
            )

        baseline_volumes = {
            m: _aggregate(self.adapter, m, baseline_window) for m in stage_metrics
        }
        anomaly_volumes = {
            m: _aggregate(self.adapter, m, anomaly_window) for m in stage_metrics
        }

        stages: list[FunnelStageDecomp] = []
        for i, (m_from, m_to) in enumerate(_pairwise(stage_metrics)):
            b_from = baseline_volumes[m_from]
            b_to = baseline_volumes[m_to]
            a_from = anomaly_volumes[m_from]
            a_to = anomaly_volumes[m_to]
            b_rate = b_to / b_from if b_from > 0 else 0.0
            a_rate = a_to / a_from if a_from > 0 else 0.0
            delta_log = (
                math.log(a_rate) - math.log(b_rate)
                if b_rate > 0 and a_rate > 0
                else 0.0
            )
            stages.append(
                FunnelStageDecomp(
                    stage_index=i,
                    from_metric=m_from,
                    to_metric=m_to,
                    baseline_from_volume=b_from,
                    baseline_to_volume=b_to,
                    anomaly_from_volume=a_from,
                    anomaly_to_volume=a_to,
                    baseline_rate=b_rate,
                    anomaly_rate=a_rate,
                    delta_log_rate=delta_log,
                )
            )

        b_first = baseline_volumes[stage_metrics[0]]
        b_last = baseline_volumes[stage_metrics[-1]]
        a_first = anomaly_volumes[stage_metrics[0]]
        a_last = anomaly_volumes[stage_metrics[-1]]
        b_funnel = b_last / b_first if b_first > 0 else 0.0
        a_funnel = a_last / a_first if a_first > 0 else 0.0
        delta_log_funnel = (
            math.log(a_funnel) - math.log(b_funnel)
            if b_funnel > 0 and a_funnel > 0
            else 0.0
        )

        sum_abs = sum(abs(s.delta_log_rate) for s in stages)
        cancellation_ratio = (
            (sum_abs - abs(delta_log_funnel)) / sum_abs
            if sum_abs > 1e-9
            else 0.0
        )
        cancellation_flag = cancellation_ratio > self.CANCELLATION_THRESHOLD

        decomposition = FunnelDecomposition(
            baseline_funnel_rate=b_funnel,
            anomaly_funnel_rate=a_funnel,
            delta_log_funnel=delta_log_funnel,
            sum_abs_stage_delta_log=sum_abs,
            cancellation_ratio=cancellation_ratio,
            stage_cancellation_flag=cancellation_flag,
        )

        function_classes = {m: _function_class(self.adapter, m) for m in stage_metrics}

        receipt = self._build_receipt(
            stage_metrics=stage_metrics,
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            stages=tuple(stages),
            decomposition=decomposition,
            function_classes=function_classes,
        )

        return FunnelKernelResult(
            stage_metrics=tuple(stage_metrics),
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            stages=tuple(stages),
            decomposition=decomposition,
            metric_function_classes=function_classes,
            receipt=receipt,
        )

    def _build_receipt(
        self,
        *,
        stage_metrics: list[str],
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
        stages: tuple[FunnelStageDecomp, ...],
        decomposition: FunnelDecomposition,
        function_classes: dict[str, str],
    ) -> StageReceipt:
        inputs = {
            "adapter_version": self.adapter.adapter_version,
            "substrate_kind": self.adapter.substrate_kind,
            "stage_metrics": list(stage_metrics),
            "baseline_window": {
                "start": baseline_window.start.isoformat(),
                "end": baseline_window.end.isoformat(),
            },
            "anomaly_window": {
                "start": anomaly_window.start.isoformat(),
                "end": anomaly_window.end.isoformat(),
            },
        }
        outputs: list[dict[str, Any]] = [asdict(s) for s in stages]
        payload = {
            "stage_metrics": list(stage_metrics),
            "baseline_window": inputs["baseline_window"],
            "anomaly_window": inputs["anomaly_window"],
            "stages": outputs,
            "decomposition": asdict(decomposition),
            "metric_function_classes": dict(function_classes),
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


def _aggregate(adapter: SubstrateAdapter, metric: str, window: TimeWindow) -> float:
    """Total of a metric across the window — sum of the only row when grouped
    by nothing.
    """
    result = adapter.compute_metric(metric=metric, group_by=[], time_window=window)
    if not result.rows:
        return 0.0
    return sum(row[1] for row in result.rows)


def _pairwise(items: list[str]) -> list[tuple[str, str]]:
    return [(items[i], items[i + 1]) for i in range(len(items) - 1)]


def _function_class(adapter: SubstrateAdapter, metric_name: str) -> str:
    """Same back-compat shim as ratio.py."""
    getter = getattr(adapter, "metric_function_class", None)
    if getter is None:
        return "exact"
    try:
        return getter(metric_name)
    except (KeyError, AttributeError, NotImplementedError):
        return "exact"
