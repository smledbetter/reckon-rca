"""Warehouse substrate adapter.

Backed by DuckDB. Reads from a registered table or view (parquet, csv, or
in-memory) and exposes the typed outputs declared in ``adapters.base``. The
warehouse spec is *declarative* — the same ``WarehouseAdapter`` class handles
NYC Taxi (trips × {borough, vendor, payment_type, hour}) and M5 Walmart
(sales × {state, store, dept, cat, item}) without case-splits.

Gate 0 pass condition: smoke test green on two structurally different specs.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import duckdb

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
from reckon_rca.receipts.schema import DiscoveryReceipt, DiscoverySource


@dataclass(frozen=True)
class DimensionDef:
    """A dimension on the fact table.

    ``column`` is the raw column name. ``hierarchy`` lists ancestor columns
    finest→coarsest (e.g., ``("store_id", "state", "country")``); empty for
    flat dimensions. Hierarchies are used by ``propagation_rules`` for
    coarse↔fine label propagation.
    """

    name: str
    column: str
    hierarchy: tuple[str, ...] = ()


@dataclass(frozen=True)
class MetricDef:
    """A metric definition.

    ``aggregation_sql`` is the DuckDB-compatible aggregation expression
    (e.g., ``"COUNT(*)"``, ``"SUM(unit_sales)"``, ``"AVG(fare_amount)"``).
    Inputs are validated at adapter construction time, not at query time, so
    bad specs fail fast.

    ``function_class`` declares whether the aggregation is exact (count, sum,
    uniqExact, count(DISTINCT ...)) or approximate (HLL ``uniq``,
    ``approx_count_distinct``, ``quantile``). Default ``"exact"``. The kernels
    record this in the receipt so a downstream auditor can see whether a
    verdict-bearing number came from an exact or approximate aggregate
    without having to re-read the metric SQL. This is the forcing-function
    role of the receipt: the kernel can't quietly use an approximate
    aggregate without it being declared.
    """

    name: str
    aggregation_sql: str
    function_class: str = "exact"  # "exact" | "approximate"


@dataclass(frozen=True)
class WarehouseSpec:
    """Declarative description of a warehouse substrate.

    The same class shape covers any star/snowflake schema. Per-substrate
    knowledge lives here, NOT in the adapter code path.
    """

    fact_table: str
    time_column: str
    dimensions: tuple[DimensionDef, ...]
    metrics: tuple[MetricDef, ...]
    spec_version: str = "0.1"

    def dimension(self, name: str) -> DimensionDef:
        for d in self.dimensions:
            if d.name == name:
                return d
        raise KeyError(f"Unknown dimension: {name!r}. Known: {[d.name for d in self.dimensions]}")

    def metric(self, name: str) -> MetricDef:
        for m in self.metrics:
            if m.name == name:
                return m
        raise KeyError(f"Unknown metric: {name!r}. Known: {[m.name for m in self.metrics]}")

    def __post_init__(self) -> None:
        # Reject duplicate dimension or metric names — silent collisions break audit re-run.
        dim_names = [d.name for d in self.dimensions]
        if len(dim_names) != len(set(dim_names)):
            raise ValueError(f"Duplicate dimension names in spec: {dim_names}")
        metric_names = [m.name for m in self.metrics]
        if len(metric_names) != len(set(metric_names)):
            raise ValueError(f"Duplicate metric names in spec: {metric_names}")


WAREHOUSE_SPECIALIST_ROLES: tuple[SpecialistRole, ...] = (
    "data_quality",
    "dimensional",
    "experiment",
    "pipeline",
    "infrastructure",
)
"""The five specialist slots from the work-version diagram. v0.1 implements
``data_quality`` and ``dimensional``; the other three are designed-but-faded
in the diagram and ship in v0.2."""


@dataclass
class WarehouseAdapter(SubstrateAdapter):
    """DuckDB-backed warehouse substrate adapter.

    Pass a ``duckdb.DuckDBPyConnection`` with the fact table already
    registered (as a view, table, or parquet/csv read). The adapter does not
    own data loading — that is the demo's responsibility, so the same
    adapter can wrap any DuckDB-accessible data source.
    """

    spec: WarehouseSpec
    connection: duckdb.DuckDBPyConnection
    discovery_source: DiscoverySource = "compiled_from_telemetry"
    discovery_notes: str | None = None
    _adapter_version: str = field(default="0.1.0", repr=False)

    # ----- identity ---------------------------------------------------------

    @property
    def substrate_kind(self) -> str:
        return "warehouse"

    @property
    def adapter_version(self) -> str:
        return f"{self._adapter_version}+spec={self.spec.spec_version}"

    # ----- typed outputs ----------------------------------------------------

    def node_schema(self) -> NodeSchema:
        # Warehouse substrate uses two node types:
        #   - "dimension_member": a single value of a dimension (e.g., borough=Manhattan)
        #   - "fact_row": a row in the fact table
        # Attributes per type are declared from the spec, not hardcoded.
        dimension_attrs = ("name", "column", "hierarchy")
        fact_attrs = (
            self.spec.time_column,
            *(d.column for d in self.spec.dimensions),
        )
        return NodeSchema(
            attributes_by_node_type={
                "dimension_member": dimension_attrs,
                "fact_row": fact_attrs,
            }
        )

    def node_records(self, time_window: TimeWindow | None = None) -> NodeRecords:
        # For Gate 0 we materialize dimension_member nodes (one per declared
        # dimension). fact_row records are NOT materialized here — pulling all
        # fact rows into Python memory defeats the warehouse-substrate
        # advantage. Downstream stages query the warehouse directly via
        # compute_metric.
        records: dict[str, NodeRecord] = {}
        for dim in self.spec.dimensions:
            node_id = f"dim:{dim.name}"
            records[node_id] = NodeRecord(
                node_id=node_id,
                node_type="dimension_member",
                attributes={
                    "name": dim.name,
                    "column": dim.column,
                    "hierarchy": dim.hierarchy,
                },
            )
        return NodeRecords(records=records)

    def node_type_vocab(self) -> tuple[NodeType, ...]:
        return ("dimension_member", "fact_row")

    def edge_type_vocab(self) -> tuple[EdgeType, ...]:
        return ("hierarchical", "fact_to_dimension")

    def propagation_rules(self) -> PropagationRules:
        return PropagationRules(
            rules={
                # Hierarchical edges: labels flow coarse↔fine (state↔store).
                # Damping per engineering review default.
                "hierarchical": PropagationRule(
                    edge_type="hierarchical",
                    direction="bidirectional_aggregation",
                ),
                # Fact-to-dimension edges: a fact row's anomaly attributes
                # to its dimension members (no propagation in the LBP sense;
                # just a structural edge for receipt traceability).
                "fact_to_dimension": PropagationRule(
                    edge_type="fact_to_dimension",
                    direction="fact_to_dim",
                    damping=1.0,
                ),
            }
        )

    def timing_profile(self) -> TimingProfile:
        # Warehouse incidents are typically detected at daily aggregation;
        # historical replay covers ~26 weeks (V0.1-PLAN.md Gate 4).
        one_day = 86_400
        return TimingProfile(
            typical_window_seconds=one_day,
            historical_replay_seconds=26 * 7 * one_day,
        )

    def specialist_roles(self) -> tuple[SpecialistRole, ...]:
        return WAREHOUSE_SPECIALIST_ROLES

    def discovery_receipt(self) -> DiscoveryReceipt:
        return DiscoveryReceipt(
            source=self.discovery_source,
            adapter_version=self.adapter_version,
            substrate_kind=self.substrate_kind,
            notes=self.discovery_notes,
        )

    # ----- discipline metadata ---------------------------------------------

    def metric_function_class(self, metric_name: str) -> str:
        """Declared exact/approximate class of a metric's aggregation.

        Read by the kernels and recorded in their receipts. Defaults to
        ``"exact"`` if the metric is unknown rather than raising, so the
        receipt-class lookup never crashes a kernel run; misuse shows up
        elsewhere (compute_metric raises KeyError).
        """
        try:
            return self.spec.metric(metric_name).function_class
        except KeyError:
            return "exact"

    # ----- query path -------------------------------------------------------

    def compute_metric(
        self,
        metric: str,
        group_by: list[str],
        time_window: TimeWindow | None = None,
    ) -> MetricResult:
        metric_def = self.spec.metric(metric)
        group_columns = [self.spec.dimension(g).column for g in group_by]

        select_clauses = [*group_columns, f"{metric_def.aggregation_sql} AS metric_value"]
        sql_parts = [
            f"SELECT {', '.join(select_clauses)}",
            f"FROM {self.spec.fact_table}",
        ]
        params: list[Any] = []
        if time_window is not None:
            sql_parts.append(f"WHERE {self.spec.time_column} >= ? AND {self.spec.time_column} < ?")
            params.extend([time_window.start, time_window.end])
        if group_columns:
            sql_parts.append(f"GROUP BY {', '.join(group_columns)}")
        # Deterministic ordering: every group column ascending, then the
        # metric. NULLS LAST so missing dimension values don't reshuffle.
        order_keys = [*group_columns, "metric_value"]
        sql_parts.append(f"ORDER BY {', '.join(f'{k} NULLS LAST' for k in order_keys)}")

        sql = "\n".join(sql_parts)
        result = self.connection.execute(sql, params).fetchall()

        rows = tuple(
            (
                {gb: _coerce(row[i]) for i, gb in enumerate(group_by)},
                float(row[-1]) if row[-1] is not None else 0.0,
            )
            for row in result
        )
        return MetricResult(
            metric=metric,
            group_by=tuple(group_by),
            rows=rows,
            time_window=time_window,
        )


def _coerce(value: Any) -> Any:
    """Normalize DuckDB return values for downstream determinism.

    datetime objects are formatted as ISO 8601 strings so receipt hashes are
    stable across timezone-naive vs. timezone-aware comparisons.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def register_table_from_records(
    connection: duckdb.DuckDBPyConnection,
    table_name: str,
    rows: Iterable[dict[str, Any]],
) -> None:
    """Helper for tests/demos: register an in-memory list of dicts as a
    DuckDB table. Real usage registers from parquet/csv directly.
    """
    rows_list = list(rows)
    if not rows_list:
        raise ValueError(f"Cannot register empty rows as table {table_name!r}")
    columns = list(rows_list[0].keys())
    columns_sql = ", ".join(columns)
    placeholders = ", ".join("?" for _ in columns)
    # Create the table from the first row to fix the schema, then bulk insert.
    connection.execute(f"DROP TABLE IF EXISTS {table_name}")
    connection.execute(
        f"CREATE TABLE {table_name} AS SELECT * FROM (VALUES ({placeholders})) AS t({columns_sql})",
        list(rows_list[0].values()),
    )
    connection.execute(f"DELETE FROM {table_name}")
    connection.executemany(
        f"INSERT INTO {table_name} ({columns_sql}) VALUES ({placeholders})",
        [list(r.values()) for r in rows_list],
    )
