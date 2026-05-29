"""Deterministic kernels.

- ``ContributionKernel`` — PRISM-pattern ranking for `simple` KPIs (sums,
  counts) by dimensional contribution × surprise.
- ``RatioKernel`` — shift-share decomposition for ratio metrics (rate × mix)
  with Simpson's-paradox flag.
- ``FunnelKernel`` — multiplicative log-linear stage decomposition for
  funnel-product metrics with stage-cancellation flag.

All three emit ``StageReceipt``s that ``rca audit`` can re-run and
hash-check. All three accept an exact-aggregate function-class declaration
from the substrate adapter (the receipt's ``metric_function_class`` field).
"""

from reckon_rca.kernel.base import CandidateRanking, KernelResult, Slice
from reckon_rca.kernel.contribution import ContributionKernel
from reckon_rca.kernel.funnel import (
    FunnelDecomposition,
    FunnelKernel,
    FunnelKernelResult,
    FunnelStageDecomp,
)
from reckon_rca.kernel.ratio import (
    RatioDecomposition,
    RatioKernel,
    RatioKernelResult,
    RatioSliceDecomp,
)

__all__ = [
    "CandidateRanking",
    "ContributionKernel",
    "FunnelDecomposition",
    "FunnelKernel",
    "FunnelKernelResult",
    "FunnelStageDecomp",
    "KernelResult",
    "RatioDecomposition",
    "RatioKernel",
    "RatioKernelResult",
    "RatioSliceDecomp",
    "Slice",
]
