"""Substrate adapters. Each adapter exposes typed outputs that downstream
stages consume without knowing the substrate kind. v0.1 ships warehouse only.
"""

from reckon_rca.adapters.base import (
    EdgeType,
    MetricResult,
    NodeRecord,
    NodeRecords,
    NodeSchema,
    NodeType,
    PropagationRule,
    PropagationRules,
    SpecialistRole,
    SubstrateAdapter,
    TimeWindow,
    TimingProfile,
)
from reckon_rca.adapters.warehouse import (
    DimensionDef,
    MetricDef,
    WarehouseAdapter,
    WarehouseSpec,
)

__all__ = [
    "DimensionDef",
    "EdgeType",
    "MetricDef",
    "MetricResult",
    "NodeRecord",
    "NodeRecords",
    "NodeSchema",
    "NodeType",
    "PropagationRule",
    "PropagationRules",
    "SpecialistRole",
    "SubstrateAdapter",
    "TimeWindow",
    "TimingProfile",
    "WarehouseAdapter",
    "WarehouseSpec",
]
