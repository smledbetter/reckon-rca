"""Substrate adapter contract.

The orchestrator never sees raw telemetry and never carries substrate-specific
configuration. It is a function of the typed outputs declared here. This is
the load-bearing abstraction for cross-substrate generalization.

See ARCHITECTURE.md §"Substrate adapter" for the design rationale.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from reckon_rca.receipts.schema import DiscoveryReceipt

# ---------------------------------------------------------------------------
# Type aliases for the adapter's typed outputs.
#
# Kept as plain str for v0.1 — the *shape* of the adapter is what matters at
# Gate 0; richer typing of node/edge vocabularies (e.g., Literal unions per
# substrate) lands when the second substrate adapter ships in v0.2.
# ---------------------------------------------------------------------------
NodeType = str
EdgeType = str
SpecialistRole = str


# ---------------------------------------------------------------------------
# Typed outputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeSchema:
    """Per-node-type attribute schema.

    A heterogeneous-node substrate (e.g., provenance: ``{process, file,
    socket}``) declares which attributes exist for each node type. A
    homogeneous-node substrate (e.g., warehouse with only ``dimension_member``
    nodes) declares one entry.
    """

    attributes_by_node_type: dict[NodeType, tuple[str, ...]]


@dataclass(frozen=True)
class NodeRecord:
    """Heterogeneous record for a single node. Not a uniform feature vector."""

    node_id: str
    node_type: NodeType
    attributes: dict[str, Any]


@dataclass(frozen=True)
class NodeRecords:
    """Mapping from node ID to typed record. Heterogeneous by ``node_type``."""

    records: dict[str, NodeRecord]

    def by_type(self, node_type: NodeType) -> dict[str, NodeRecord]:
        return {nid: rec for nid, rec in self.records.items() if rec.node_type == node_type}


@dataclass(frozen=True)
class PropagationRule:
    """Belief-propagation rule for a single edge type.

    ``direction`` declares which way labels flow (caller→callee for RPC,
    parent→child for process fork, upstream→downstream for physical pipe,
    coarse→fine for warehouse hierarchical aggregation). ``damping`` is the
    LBP damping factor (0.5 default per engineering review).
    """

    edge_type: EdgeType
    direction: str  # free-form for v0.1; codified in v0.2 once second substrate ships
    damping: float = 0.5


@dataclass(frozen=True)
class PropagationRules:
    rules: dict[EdgeType, PropagationRule]


@dataclass(frozen=True)
class TimingProfile:
    """Incident-window semantics. Microservice = minutes; provenance = days;
    sensor = sub-second; warehouse = days/weeks/months.
    """

    typical_window_seconds: int
    historical_replay_seconds: int


@dataclass(frozen=True)
class TimeWindow:
    """Half-open ``[start, end)``."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class MetricResult:
    """A grouped metric computation result.

    ``rows`` is a list of ``(group_key_dict, value)`` tuples. The list is
    ordered deterministically — re-running the same query returns the same
    row order, which is required for Gate 5 (receipt re-run).
    """

    metric: str
    group_by: tuple[str, ...]
    rows: tuple[tuple[dict[str, Any], float], ...]
    time_window: TimeWindow | None = None


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class SubstrateAdapter(ABC):
    """Contract every substrate adapter implements.

    The base class declares *what* the adapter must produce; concrete
    subclasses declare *how* (DuckDB query, OTel trace parsing, sensor
    timeseries decoding, etc.). The orchestrator only ever calls these
    methods — it never branches on ``substrate_kind``.

    Adding a new substrate is implementing this interface, not changing the
    orchestrator.
    """

    @property
    @abstractmethod
    def substrate_kind(self) -> str:
        """e.g., ``"warehouse"``, ``"microservice"``, ``"sensor"``, ``"provenance"``."""

    @property
    @abstractmethod
    def adapter_version(self) -> str:
        """Pinned in receipts so a later adapter fix can flip affected verdicts."""

    @abstractmethod
    def node_schema(self) -> NodeSchema: ...

    @abstractmethod
    def node_records(self, time_window: TimeWindow | None = None) -> NodeRecords: ...

    @abstractmethod
    def node_type_vocab(self) -> tuple[NodeType, ...]: ...

    @abstractmethod
    def edge_type_vocab(self) -> tuple[EdgeType, ...]: ...

    @abstractmethod
    def propagation_rules(self) -> PropagationRules: ...

    @abstractmethod
    def timing_profile(self) -> TimingProfile: ...

    @abstractmethod
    def specialist_roles(self) -> tuple[SpecialistRole, ...]: ...

    @abstractmethod
    def discovery_receipt(self) -> DiscoveryReceipt: ...

    @abstractmethod
    def compute_metric(
        self,
        metric: str,
        group_by: list[str],
        time_window: TimeWindow | None = None,
    ) -> MetricResult:
        """Compute a metric grouped by the given dimensions over an optional
        time window. Used by the kernel (contribution analysis) and the
        falsification layer (temporal replay). Result row order MUST be
        deterministic.
        """
