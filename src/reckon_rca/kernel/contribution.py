"""Contribution-analysis kernel.

For each declared dimension, ranks slices by the product of two normalized
score components: absolute contribution (raw delta in metric, baseline
scaled to anomaly window length) and surprise (Poisson z-magnitude). The
``coverage`` score (baseline proportion) is reported per candidate but does
NOT directly factor into the ranking — high contribution and high surprise
are the load-bearing signals; coverage tells the operator how much of the
total movement this slice explains.

Receipt is deterministically hashable; ``rca audit`` re-runs the kernel
with the same inputs and asserts ``outputs_hash`` matches.

PRISM lineage: PRISM ([arXiv:2601.21359](https://arxiv.org/abs/2601.21359))
decomposes anomaly into internal + external scores ranked by additive or
conjunctive combination. v0.1's contribution + surprise composition is
PRISM-pattern (rank-based, not magnitude-based) adapted for the warehouse
substrate where there is no caller/callee axis. v0.2 can layer
internal/external decomposition on top once the propagation_rules from the
substrate adapter are wired into the kernel.
"""

from __future__ import annotations

import math
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from reckon_rca import __version__
from reckon_rca._hashing import stable_hash
from reckon_rca.adapters.base import SubstrateAdapter, TimeWindow
from reckon_rca.kernel.base import CandidateRanking, KernelResult, Slice
from reckon_rca.receipts.schema import StageReceipt


class ContributionKernel:
    """Deterministic kernel: ranks dimensional slices by contribution + surprise."""

    STAGE_SUBTYPE = "contribution_analysis"

    def __init__(
        self,
        adapter: SubstrateAdapter,
        package_version: str = __version__,
    ) -> None:
        self.adapter = adapter
        self.package_version = package_version

    def rank(
        self,
        metric: str,
        dimensions: list[str],
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
        top_k: int = 10,
    ) -> KernelResult:
        if not dimensions:
            raise ValueError("rank() requires at least one dimension to slice by")
        if top_k <= 0:
            raise ValueError(f"top_k must be positive, got {top_k}")

        scale = _window_scale(baseline_window, anomaly_window)
        candidates: list[CandidateRanking] = []

        for dim_name in dimensions:
            baseline_result = self.adapter.compute_metric(
                metric=metric, group_by=[dim_name], time_window=baseline_window
            )
            anomaly_result = self.adapter.compute_metric(
                metric=metric, group_by=[dim_name], time_window=anomaly_window
            )

            baseline_by_value = {
                row[0][dim_name]: row[1] for row in baseline_result.rows
            }
            anomaly_by_value = {
                row[0][dim_name]: row[1] for row in anomaly_result.rows
            }
            total_baseline = sum(baseline_by_value.values()) or 1.0

            all_values = set(baseline_by_value) | set(anomaly_by_value)
            for value in all_values:
                baseline_value = baseline_by_value.get(value, 0.0)
                anomaly_value = anomaly_by_value.get(value, 0.0)
                expected = baseline_value * scale
                contribution = anomaly_value - expected
                coverage = baseline_value / total_baseline
                surprise = abs(contribution) / math.sqrt(max(expected, 1.0))
                candidates.append(
                    CandidateRanking(
                        slice=Slice(cut=((dim_name, value),)),
                        contribution=contribution,
                        coverage=coverage,
                        surprise=surprise,
                        score=0.0,  # filled in below after normalization
                        baseline_value=baseline_value,
                        anomaly_value=anomaly_value,
                    )
                )

        ranked = self._normalize_and_rank(candidates, top_k=top_k)
        receipt = self._build_receipt(
            metric=metric,
            dimensions=dimensions,
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            top_k=top_k,
            ranked=ranked,
        )
        return KernelResult(
            metric=metric,
            dimensions=tuple(dimensions),
            baseline_window=baseline_window,
            anomaly_window=anomaly_window,
            candidates=ranked,
            receipt=receipt,
        )

    @staticmethod
    def _normalize_and_rank(
        candidates: list[CandidateRanking], top_k: int
    ) -> tuple[CandidateRanking, ...]:
        if not candidates:
            return ()
        max_contribution = max(abs(c.contribution) for c in candidates) or 1.0
        max_surprise = max(c.surprise for c in candidates) or 1.0
        scored: list[CandidateRanking] = []
        for c in candidates:
            contribution_norm = abs(c.contribution) / max_contribution
            surprise_norm = c.surprise / max_surprise
            score = contribution_norm * surprise_norm
            scored.append(
                CandidateRanking(
                    slice=c.slice,
                    contribution=c.contribution,
                    coverage=c.coverage,
                    surprise=c.surprise,
                    score=score,
                    baseline_value=c.baseline_value,
                    anomaly_value=c.anomaly_value,
                )
            )
        # Descending by score; ties broken by slice cut for deterministic order.
        scored.sort(key=lambda c: (-c.score, c.slice.cut))
        return tuple(scored[:top_k])

    def _build_receipt(
        self,
        *,
        metric: str,
        dimensions: list[str],
        baseline_window: TimeWindow,
        anomaly_window: TimeWindow,
        top_k: int,
        ranked: tuple[CandidateRanking, ...],
    ) -> StageReceipt:
        inputs = {
            "adapter_version": self.adapter.adapter_version,
            "substrate_kind": self.adapter.substrate_kind,
            "metric": metric,
            "dimensions": list(dimensions),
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
        outputs: list[dict[str, Any]] = [asdict(c) for c in ranked]
        payload = {
            "metric": metric,
            "dimensions": list(dimensions),
            "baseline_window": inputs["baseline_window"],
            "anomaly_window": inputs["anomaly_window"],
            "candidates": outputs,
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


def _window_scale(baseline: TimeWindow, anomaly: TimeWindow) -> float:
    """Return ``len(anomaly) / len(baseline)`` so baseline-vs-anomaly
    comparison is fair when the windows differ in length. Defaults to
    ``1.0`` if the baseline is degenerate."""
    baseline_seconds = (baseline.end - baseline.start).total_seconds()
    anomaly_seconds = (anomaly.end - anomaly.start).total_seconds()
    if baseline_seconds <= 0:
        return 1.0
    return anomaly_seconds / baseline_seconds
