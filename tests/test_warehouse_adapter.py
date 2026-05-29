"""Gate 0 smoke test.

Pass condition (per V0.1-PLAN.md): the same ``WarehouseAdapter`` class
handles two structurally different warehouse substrates (NYC Yellow Taxi:
trips × {borough, vendor, payment_type}; M5 Walmart: sales × {state, store,
cat, dept, item}) without substrate-specific case-splits in the adapter
code. Substrate knowledge lives in the declarative ``WarehouseSpec``, not in
the adapter implementation.

Kill criterion: if either fixture forces a case-split inside ``WarehouseAdapter``
or the ``SubstrateAdapter`` base, refactor before proceeding to Gate 1.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from reckon_rca.adapters import (
    NodeSchema,
    PropagationRules,
    SubstrateAdapter,
    TimeWindow,
    WarehouseAdapter,
)
from reckon_rca.receipts import DiscoveryReceipt

# ---------------------------------------------------------------------------
# Identity + typed outputs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adapter_fixture", ["nyc_taxi_adapter", "m5_walmart_adapter"]
)
def test_adapter_identity(adapter_fixture: str, request: pytest.FixtureRequest) -> None:
    adapter: WarehouseAdapter = request.getfixturevalue(adapter_fixture)

    assert isinstance(adapter, SubstrateAdapter)
    assert adapter.substrate_kind == "warehouse"
    assert adapter.adapter_version.startswith("0.1.0+spec=")


@pytest.mark.parametrize(
    "adapter_fixture", ["nyc_taxi_adapter", "m5_walmart_adapter"]
)
def test_adapter_typed_outputs_present(
    adapter_fixture: str, request: pytest.FixtureRequest
) -> None:
    adapter: WarehouseAdapter = request.getfixturevalue(adapter_fixture)

    schema = adapter.node_schema()
    assert isinstance(schema, NodeSchema)
    assert "dimension_member" in schema.attributes_by_node_type
    assert "fact_row" in schema.attributes_by_node_type

    records = adapter.node_records()
    # One dimension_member node per declared dimension.
    assert len(records.records) == len(adapter.spec.dimensions)
    assert all(rec.node_type == "dimension_member" for rec in records.records.values())

    assert adapter.node_type_vocab() == ("dimension_member", "fact_row")
    assert "hierarchical" in adapter.edge_type_vocab()
    assert isinstance(adapter.propagation_rules(), PropagationRules)
    assert adapter.timing_profile().historical_replay_seconds > 0
    assert "data_quality" in adapter.specialist_roles()
    assert "dimensional" in adapter.specialist_roles()

    receipt = adapter.discovery_receipt()
    assert isinstance(receipt, DiscoveryReceipt)
    assert receipt.substrate_kind == "warehouse"


# ---------------------------------------------------------------------------
# compute_metric smoke
# ---------------------------------------------------------------------------


def test_nyc_taxi_compute_metric_returns_grouped_counts(
    nyc_taxi_adapter: WarehouseAdapter,
) -> None:
    result = nyc_taxi_adapter.compute_metric(metric="trip_count", group_by=["borough"])

    assert result.metric == "trip_count"
    assert result.group_by == ("borough",)
    boroughs = {row[0]["borough"]: row[1] for row in result.rows}
    # Manhattan synthesized at 10 trips/day × 5 days × 2 vendors × 2 payment_types = 200.
    # Brooklyn synthesized at 4 trips/day × same multipliers = 80.
    assert boroughs["Manhattan"] == 200
    assert boroughs["Brooklyn"] == 80


def test_m5_walmart_compute_metric_picks_up_snap_bump(
    m5_walmart_adapter: WarehouseAdapter,
) -> None:
    result = m5_walmart_adapter.compute_metric(metric="unit_sales", group_by=["state", "dept"])

    state_dept = {(row[0]["state"], row[0]["dept"]): row[1] for row in result.rows}
    # On day 0 only, TX × FOODS_3 has units = 5 + 3 = 8 (other days = 5).
    # Across 7 days × 1 store × 2 items = 14 row-pairs in TX.FOODS_3:
    #   day 0: 2 items × (5 + 3) = 16
    #   days 1-6: 6 days × 2 items × 5 = 60
    # Total: 76.
    assert state_dept[("TX", "FOODS_3")] == 76
    # CA × FOODS_3 has no SNAP bump: 7 days × 2 stores × 2 items × 5 = 140.
    assert state_dept[("CA", "FOODS_3")] == 140


def test_compute_metric_is_deterministic_across_runs(
    nyc_taxi_adapter: WarehouseAdapter,
) -> None:
    """Gate 5 prerequisite: row order must be deterministic so receipt
    re-run produces identical ``outputs_hash``. This test is the smallest
    early signal that the determinism contract holds."""
    a = nyc_taxi_adapter.compute_metric(
        metric="trip_count", group_by=["borough", "vendor"]
    )
    b = nyc_taxi_adapter.compute_metric(
        metric="trip_count", group_by=["borough", "vendor"]
    )
    assert a.rows == b.rows


def test_compute_metric_respects_time_window(
    nyc_taxi_adapter: WarehouseAdapter,
) -> None:
    window = TimeWindow(start=datetime(2020, 3, 1), end=datetime(2020, 3, 3))
    result = nyc_taxi_adapter.compute_metric(
        metric="trip_count", group_by=["borough"], time_window=window
    )
    boroughs = {row[0]["borough"]: row[1] for row in result.rows}
    # 2 days × 10 trips/day × 2 vendors × 2 payment_types = 80.
    assert boroughs["Manhattan"] == 80
    # 2 days × 4 trips/day × 2 × 2 = 32.
    assert boroughs["Brooklyn"] == 32


# ---------------------------------------------------------------------------
# Spec validation
# ---------------------------------------------------------------------------


def test_unknown_metric_raises(nyc_taxi_adapter: WarehouseAdapter) -> None:
    with pytest.raises(KeyError, match="Unknown metric"):
        nyc_taxi_adapter.compute_metric(metric="orders", group_by=["borough"])


def test_unknown_group_by_dimension_raises(nyc_taxi_adapter: WarehouseAdapter) -> None:
    with pytest.raises(KeyError, match="Unknown dimension"):
        nyc_taxi_adapter.compute_metric(metric="trip_count", group_by=["state"])


# ---------------------------------------------------------------------------
# Gate 0 explicit cross-substrate check
# ---------------------------------------------------------------------------


def test_gate_0_pass_condition_no_substrate_case_splits(
    nyc_taxi_adapter: WarehouseAdapter,
    m5_walmart_adapter: WarehouseAdapter,
) -> None:
    """Gate 0 pass condition restated as a single assertion: the same
    adapter class produces the full typed-output surface for two
    structurally different substrates, and ``compute_metric`` returns
    sensible results for both, without the adapter implementation knowing
    which dataset it's wrapping.
    """
    for adapter, metric, group_by in [
        (nyc_taxi_adapter, "trip_count", ["borough"]),
        (m5_walmart_adapter, "unit_sales", ["state"]),
    ]:
        # All typed outputs produce something non-empty for both substrates.
        assert adapter.node_schema().attributes_by_node_type
        assert adapter.node_records().records
        assert adapter.node_type_vocab()
        assert adapter.edge_type_vocab()
        assert adapter.propagation_rules().rules
        assert adapter.timing_profile().typical_window_seconds > 0
        assert adapter.specialist_roles()
        assert adapter.discovery_receipt().substrate_kind == "warehouse"
        # And compute_metric returns at least one row for both.
        result = adapter.compute_metric(metric=metric, group_by=group_by)
        assert len(result.rows) > 0
