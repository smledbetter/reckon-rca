"""Kernel result types.

Kernels rank dimensional slices for a metric movement between two time
windows. The result is a typed list of ranked candidates plus a stage
receipt that lets ``rca audit`` re-run the kernel and assert the output
hash matches.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from reckon_rca.adapters.base import TimeWindow
from reckon_rca.receipts.schema import StageReceipt


@dataclass(frozen=True, order=True)
class Slice:
    """A dimensional cut, e.g., ``Slice.of(borough="Manhattan")`` or
    ``Slice.of(state="TX", dept="FOODS_3")``.

    ``cut`` is a tuple of ``(dim_name, dim_value)`` pairs, sorted by name so
    two ``Slice``s with the same cut hash to the same value regardless of
    construction order. Hashable; usable as dict key.
    """

    cut: tuple[tuple[str, Any], ...]

    @classmethod
    def of(cls, **kwargs: Any) -> Slice:
        return cls(cut=tuple(sorted(kwargs.items())))

    def as_dict(self) -> dict[str, Any]:
        return dict(self.cut)


@dataclass(frozen=True)
class CandidateRanking:
    """A single ranked candidate slice.

    ``contribution`` — raw absolute delta in the metric for this slice
    (anomaly value minus baseline value, scaled to anomaly window length).
    Sign indicates direction.

    ``coverage`` — share of the metric this slice represented in the
    baseline window, in ``[0, 1]``. High coverage means a small relative
    change has a big absolute impact.

    ``surprise`` — magnitude of the metric movement under the kernel's null
    hypothesis. v0.1 uses Poisson surprise ``|delta| / sqrt(max(expected, 1))``;
    v0.2+ can swap in z-score against a historical-window distribution.

    ``score`` — combined ranking score in ``[0, 1]``. Sort descending; ties
    broken by ``slice.cut`` for determinism.
    """

    slice: Slice
    contribution: float
    coverage: float
    surprise: float
    score: float
    baseline_value: float
    anomaly_value: float


@dataclass(frozen=True)
class KernelResult:
    """Output of one kernel invocation.

    ``candidates`` is sorted descending by ``score``; tie-breaks by
    ``slice.cut``. ``receipt`` lets ``rca audit`` re-run the kernel and
    assert ``outputs_hash`` matches.
    """

    metric: str
    dimensions: tuple[str, ...]
    baseline_window: TimeWindow
    anomaly_window: TimeWindow
    candidates: tuple[CandidateRanking, ...]
    receipt: StageReceipt
